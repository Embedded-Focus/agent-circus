"""Gateway to the microsandbox Python SDK.

One module owns all SDK access. Callers ask the gateway for logical
operations; the gateway talks to the async SDK and converts its
results into the agent-circus dataclasses (:class:`agent_circus.sandbox.
SandboxInfo` and friends), so parsers and formatters stay unchanged.

Exception mapping: every SDK failure surfaces as
:class:`agent_circus.exceptions.MsbCommandError` whose message names
the failed operation and carries the same remediation hint that a
failed binary call would show. Finer-grained mapping (not-found,
image-in-use) lands with the call sites that consume it, in later
phases.

The SDK runs the ``msb`` binary as its runtime. The gateway pins the
binary that :func:`agent_circus.msb.resolve_msb_binary` resolved (the
configured ``[msb] binary``, the wheel-bundled binary, or ``PATH``)
into the SDK with ``set_runtime_msb_path``, so both paths use the same
runtime home and see the same sandboxes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, TypeVar

import microsandbox
from microsandbox_core._native import set_runtime_msb_path
from microsandbox_core.errors import (
    ImageNotFoundError,
    MicrosandboxError,
    SandboxNotFoundError,
)

from .exceptions import ConfigurationError, MsbCommandError
from .exec_ import COPY_CHUNK, read_input_chunk, remove_guest_symlink_command
from .images import ImageEntry
from .msb import remediation_hint, resolve_msb_binary
from .sandbox import SandboxInfo, SandboxMetrics, VolumeInfo

logger = logging.getLogger(__name__)

#: Values the backend switch accepts during the migration.
BackendName = Literal["sdk", "cli"]

#: Environment variable that selects the backend during the migration.
#: Default ``cli`` until Phase 6; removed together with the switch.
BACKEND_ENV_VAR = "AGENT_CIRCUS_MSB_BACKEND"

T = TypeVar("T")


@dataclass(frozen=True)
class ExecOutcome:
    """Result of one captured guest command, the ``msb exec`` analogue.

    :ivar exit_code: Exit code of the guest command.
    :ivar stdout: Guest stdout as text.
    :ivar stderr: Guest stderr as text.
    """

    exit_code: int
    stdout: str
    stderr: str


def _exec_failure_message(name: str, outcome: ExecOutcome) -> str:
    """Build the failure message of a failed ``check`` exec.

    The shape matches :meth:`agent_circus.msb.MsbInvoker.run` for the
    same failure (``msb exec <name> failed with exit code N``), so
    callers show the same text on both backends.

    :param name: Sandbox name the command ran in.
    :param outcome: The failed outcome.
    :returns: The message, with the remediation hint appended when the
        stderr matches one.
    """
    return (
        f"msb exec {name} failed with exit code {outcome.exit_code}: "
        f"{outcome.stderr.strip()}{remediation_hint(outcome.stderr)}"
    )


async def _exec_on(
    sb: Any,
    name: str,
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    workdir: str | None = None,
    user: str | None = None,
    stdin_bytes: bytes | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> ExecOutcome:
    """Run one captured guest command on an existing sandbox handle.

    The native call and the outcome conversion behind
    :meth:`MsbSdkGateway.exec`; callers that already hold the handle
    (for example :meth:`MsbSdkGateway.copy_file`) reuse it instead of
    fetching the sandbox again.

    :param sb: SDK ``Sandbox`` handle.
    :param name: Sandbox name, for the failure message.
    :param command: Command and arguments.
    :param env: Per-execution guest environment overrides.
    :param workdir: Guest working directory.
    :param user: Guest user.
    :param stdin_bytes: Bytes to feed the guest command's stdin, or
        ``None`` to disconnect stdin.
    :param timeout: Seconds the SDK waits for the command.
    :param check: Raise on a non-zero exit instead of returning.
    :returns: Exit code, stdout, and stderr as text.
    :raises MsbCommandError: If the SDK call fails or ``check=True``
        and the exit code is non-zero.
    """
    try:
        output: Any = await sb.exec(
            command[0],
            list(command[1:]),
            cwd=workdir,
            user=user,
            env=dict(env) if env else None,
            timeout=timeout,
            # Isolation first (M19): the host stdin never reaches the
            # guest command; fixed bytes ride Stdin.bytes().
            stdin=(
                _sdk().Stdin.bytes(stdin_bytes)
                if stdin_bytes is not None
                else _sdk().Stdin.null()
            ),
        )
    except MicrosandboxError as e:
        raise _map_error("exec", e) from e
    outcome = ExecOutcome(
        exit_code=int(output.exit_code),
        stdout=output.stdout_text,
        stderr=output.stderr_text,
    )
    if check and outcome.exit_code != 0:
        raise MsbCommandError(
            _exec_failure_message(name, outcome),
            returncode=outcome.exit_code,
            stderr=outcome.stderr,
        )
    return outcome


def _image_reference(image: Any) -> str | None:
    """Return the OCI reference that a saved-config image value names.

    The saved config reports the image differently per context kind:
    remote sandboxes carry a plain reference string, local sandboxes a
    tagged mapping such as ``{"Oci": {"reference": ..., "root_disk":
    ...}}`` for an OCI image (host-verified shape, see
    ``tasks/msb-sdk-spike/RESULTS.md``, gap G1). Bind and disk sources
    carry their own tagged mappings, which name no OCI reference.

    :param image: Value of ``config()["spec"]["image"]``.
    :returns: The OCI reference, or ``None`` when the shape carries
        none.
    """
    if isinstance(image, str) and image:
        return image
    if isinstance(image, dict):
        oci = image.get("Oci")
        if isinstance(oci, dict):
            reference = oci.get("reference")
            if isinstance(reference, str) and reference:
                return reference
    return None


def exec_outcome_from_completed(result: Any) -> ExecOutcome:
    """Convert a completed binary-invoker run into an :class:`ExecOutcome`.

    Call sites that keep the binary invoker on the cli backend convert
    its ``subprocess.CompletedProcess`` into the same shape the gateway
    ``exec`` returns, so a caller can handle both backends with one
    outcome type.

    :param result: Completed invoker run (``capture_output=True``).
    :returns: Exit code and output text; ``None`` streams read as empty
        text.
    """
    return ExecOutcome(
        exit_code=result.returncode,
        stdout=result.stdout or "",
        stderr=result.stderr or "",
    )


def _sdk() -> Any:
    """Return the SDK module.

    The native classes in ``microsandbox_core._native`` are built at
    runtime from a schema, so a type checker cannot see their
    attributes. All SDK attribute access goes through this accessor,
    whose ``Any`` return type keeps the dynamic surface in one place.
    """
    return microsandbox


async def _wait_exit_code(handle: Any) -> int:
    """Wait for an ``ExecHandle`` and return its exit code.

    :param handle: SDK ``ExecHandle``.
    :returns: The guest exit code.
    :raises MicrosandboxError: If the wait fails.
    """
    code, _success = await handle.wait()
    return int(code)


def _queue_chunk(
    loop: asyncio.AbstractEventLoop,
    chunks: asyncio.Queue[bytes | None],
    host_gone: asyncio.Event,
    chunk: bytes | None,
) -> None:
    """Queue a chunk from the reader thread; ignore a closed loop.

    The reader thread can outlive the session (the pumps are cancelled
    as soon as one side ends), so a chunk queued after the loop closed
    is dropped instead of raising in the thread.

    :param loop: The session's event loop.
    :param chunks: Queue the stdin pump reads.
    :param host_gone: Event set when the host side went away.
    :param chunk: The chunk, or ``None`` for EOF.
    """
    try:
        loop.call_soon_threadsafe(chunks.put_nowait, chunk)
    except RuntimeError:
        # The loop closed while the thread was still reading; the
        # session is over either way.
        host_gone.set()


async def _close_sink_best_effort(sink: Any) -> None:
    if sink is None:
        return
    try:
        await sink.close()
    except Exception as e:  # noqa: BLE001 - the guest side is ending anyway
        logger.debug("ACP stdin sink close failed: %s", e)


async def _kill_best_effort(handle: Any) -> None:
    """Kill an ``ExecHandle``; a failing kill only logs.

    :param handle: SDK ``ExecHandle``.
    """
    try:
        await handle.kill()
    except Exception as e:  # noqa: BLE001 - the guest may have ended already
        logger.debug("ACP stream kill failed (already ended?): %s", e)


async def _forward_piped_stream(
    handle: Any,
    *,
    operation: str,
    stdin: Any,
    stdout: Any,
    stderr: Any,
    observer: Callable[[str, bytes], None] | None = None,
    grace_seconds: float | None = None,
) -> int:
    """Pump one ``exec_stream`` session with a piped stdin to the host.

    Shared by the ACP stream and the piped exec: a reader thread
    forwards the host stdin to the guest sink (the sink closes at EOF,
    so the guest sees the end of its input), stdout events are written
    to *stdout* chunk by chunk, and stderr events go to *stderr*
    (``None`` discards them). The guest's exit code comes from the
    stream's ``exited`` event; the handle has one event channel, so
    ``wait()`` runs only after the stream ended, if a code is still
    missing.

    *grace_seconds* bounds the wait after stdin EOF: a guest that is
    still alive when it expires is killed and the session reports 0
    (the ACP rule). ``None`` waits without a limit, so a long command
    with stdin at EOF runs to its end (the piped exec rule). A host
    side that goes away (a broken stdout, a stdin read error) kills
    the guest and reports 0 in both modes.

    :param handle: SDK ``ExecHandle`` of the ``Stdin.pipe()`` stream.
    :param operation: Operation name for the error messages.
    :param stdin: Host stdin (binary).
    :param stdout: Host stdout (binary).
    :param stderr: Sink for guest stderr chunks (binary), or ``None``.
    :param observer: Optional callback for exact stream chunks, called
        with the direction (``client-to-agent``, ``agent-to-client``,
        ``agent-stderr``).
    :param grace_seconds: Seconds between stdin EOF and the kill;
        ``None`` waits without a limit.
    :returns: The guest exit code; 0 when the host side went away.
    :raises MsbCommandError: If the stream fails.
    """
    loop = asyncio.get_running_loop()
    sink = handle.take_stdin()
    host_gone = asyncio.Event()
    chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
    # The exit code rides the stream itself: the "exited" event is
    # the last one the output pump reads ("failed" ends the stream
    # without a code). The handle has one event channel, so the
    # pump must be the only reader while it iterates; wait() runs
    # after the stream ended, if a code is still missing.
    exit_code: list[int | None] = [None]

    def _read_host_stdin() -> None:
        """Read the host stdin in a thread; queue chunks for the pump."""
        try:
            while True:
                # read_input_chunk reads the fd (os.read) when there is
                # one: a read1 on the buffered sys.stdin would hold the
                # buffer lock, and this daemon thread parked in it at
                # interpreter shutdown aborts the process (signal 6)
                # instead of returning the guest's exit code.
                chunk = read_input_chunk(stdin, COPY_CHUNK)
                if not chunk:
                    break
                _queue_chunk(loop, chunks, host_gone, chunk)
        except (OSError, ValueError):
            loop.call_soon_threadsafe(host_gone.set)
        finally:
            _queue_chunk(loop, chunks, host_gone, None)

    reader = threading.Thread(target=_read_host_stdin, name="exec-stdin", daemon=True)
    reader.start()

    async def pump_stdin() -> None:
        """Forward queued host chunks to the guest sink.

        At host stdin EOF the sink is closed so the guest sees the
        end of its input; the output pump keeps running, so output the
        guest writes after EOF still reaches the host.
        """
        while True:
            chunk = await chunks.get()
            if chunk is None or host_gone.is_set():
                break
            if observer is not None:
                observer("client-to-agent", chunk)
            await sink.write(chunk)
        if not host_gone.is_set():
            await _close_sink_best_effort(sink)

    async def pump_output() -> None:
        """Write guest stdout out, route stderr to the sink, and
        take the exit code from the stream end."""
        async for event in handle:
            if event.event_type == "exited":
                exit_code[0] = event.code
                continue
            if not event.data:
                continue
            data = bytes(event.data)
            if event.event_type == "stdout":
                if observer is not None:
                    observer("agent-to-client", data)
                try:
                    stdout.write(data)
                    stdout.flush()
                except (OSError, ValueError):
                    # The pump runs in the loop, so the event can be
                    # set directly; a thread would need the safe
                    # call below.
                    host_gone.set()
                    return
            elif event.event_type == "stderr":
                if observer is not None:
                    observer("agent-stderr", data)
                if stderr is not None:
                    try:
                        stderr.write(data)
                        stderr.flush()
                    except (OSError, ValueError):
                        pass

    stdin_task = asyncio.create_task(pump_stdin())
    output_task = asyncio.create_task(pump_output())
    done, _pending = await asyncio.wait(
        {stdin_task, output_task}, return_when=asyncio.FIRST_COMPLETED
    )
    # The guest gets the grace period (when one is set) to exit on its
    # own: the stream end (which carries the exit code) or a host-side
    # failure ends the wait. After the grace period the guest is
    # killed and the session reports 0. Only tasks that can still end
    # the wait are awaited, so a finished output pump cannot turn the
    # wait into a busy spin while the exit code lags.
    host_gone_task: asyncio.Task[bool] = asyncio.create_task(host_gone.wait())
    deadline = None if grace_seconds is None else loop.time() + grace_seconds
    while not output_task.done() and not host_gone.is_set():
        if deadline is not None and loop.time() >= deadline:
            break
        pending = [t for t in (output_task, host_gone_task) if not t.done()]
        if not pending:
            break
        timeout = None if deadline is None else max(deadline - loop.time(), 0.0)
        await asyncio.wait(
            pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
    if host_gone.is_set() or not output_task.done():
        # The host side went away (a broken stdout or a stdin read
        # error), or the grace period expired with the guest still
        # running: kill the guest and report 0. One kill covers
        # both cases, so the guest is never killed twice.
        await _kill_best_effort(handle)
        # Give the output pump a moment to flush the stream end, so
        # no final bytes are dropped, then stop the pumps and the
        # host-gone waiter (it never completes on its own; the
        # event may simply never be set).
        await asyncio.wait({output_task}, timeout=1.0)
        for task in (stdin_task, output_task, host_gone_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(
            stdin_task, output_task, host_gone_task, return_exceptions=True
        )
        return 0
    # The stream ended with the guest exit. Stop the stdin pump (it
    # is blocked on the queue when the host was still sending) and
    # the host-gone waiter.
    for task in (stdin_task, host_gone_task):
        if not task.done():
            task.cancel()
    await asyncio.gather(stdin_task, host_gone_task, return_exceptions=True)
    if stdin_task not in done:
        # The guest output ended while the host was still sending:
        # the stdin pump is stopped now, so close the sink here.
        await _close_sink_best_effort(sink)
    code = exit_code[0]
    if code is None:
        # The stream ended without an "exited" event. The iteration
        # is over, so wait() no longer competes for the shared
        # event channel. The wait is bounded by the grace budget,
        # so a handle that never answers cannot hold the session.
        try:
            code = await asyncio.wait_for(_wait_exit_code(handle), grace_seconds)
        except TimeoutError:
            await _kill_best_effort(handle)
            return 0
        except MicrosandboxError as e:
            raise _map_error(operation, e) from e
    return int(code)


class ShellSession:
    """One browser shell session over the SDK ``exec_stream``.

    Wraps an ``ExecHandle`` opened with ``tty=True`` and a piped stdin
    (G13): output events stream the PTY, the sink takes browser input,
    and ``resize`` resizes the guest terminal. One session per object;
    the caller (the shell manager) owns the lifetime and ends it with
    :meth:`terminate`.
    """

    def __init__(self, handle: Any, cols: int, rows: int) -> None:
        """Store the handle and apply the initial terminal size.

        :param handle: SDK ``ExecHandle`` of the ``tty=True`` stream.
        :param cols: Initial terminal columns.
        :param rows: Initial terminal rows.
        """
        self._handle = handle
        self._sink: Any = None
        self._events: Any = None
        self._terminated = False
        self._initial_cols = cols
        self._initial_rows = rows

    async def _ensure_started(self) -> None:
        """Take the stdin sink and apply the initial terminal size.

        Idempotent: the first read, write, or resize triggers it, so a
        session that never writes still gets its size.
        """
        if self._events is None:
            self._events = aiter(self._handle)
            self._sink = self._handle.take_stdin()
            await self._handle.resize(self._initial_rows, self._initial_cols)

    async def read(self) -> bytes:
        """Return the next PTY output chunk, or ``b""`` at the end.

        With ``tty=True`` the guest merges stderr into the PTY, so
        every ``stdout`` event is terminal output. Non-output events
        (for example a PID notification) are skipped, in a loop: a run
        of them must not grow the call stack.

        :returns: Output bytes; ``b""`` when the session ended.
        :raises MsbCommandError: If the stream fails.
        """
        await self._ensure_started()
        while True:
            try:
                event = await anext(self._events)
            except StopAsyncIteration:
                return b""
            except MicrosandboxError as e:
                raise _map_error("exec --tty", e) from e
            if event.event_type == "stdout" and event.data:
                return bytes(event.data)
            if event.event_type in ("exited", "failed"):
                return b""

    async def write(self, data: bytes) -> None:
        """Send browser input to the guest PTY.

        Writes after the session ended are ignored.

        :param data: Raw input bytes.
        """
        await self._ensure_started()
        if self._terminated or self._sink is None:
            return
        try:
            await self._sink.write(data)
        except MicrosandboxError as e:
            raise _map_error("exec --tty", e) from e

    async def resize(self, cols: int, rows: int) -> None:
        """Resize the guest terminal.

        :param cols: Terminal columns (1..1000).
        :param rows: Terminal rows (1..500).
        """
        await self._ensure_started()
        if self._terminated:
            return
        try:
            await self._handle.resize(rows, cols)
        except MicrosandboxError as e:
            raise _map_error("exec --tty", e) from e

    async def wait(self) -> int | None:
        """Return the session's exit code.

        :returns: The exit code, or ``None`` when the session failed
            without one.
        """
        try:
            code, _success = await self._handle.wait()
            return int(code)
        except MicrosandboxError:
            return None

    async def terminate(self) -> None:
        """End the session. Idempotent, best effort.

        Kills the guest process; a session that already ended is
        ignored, and a failing kill only logs (the browser side is
        gone anyway).
        """
        if self._terminated:
            return
        self._terminated = True
        try:
            await self._handle.kill()
        except Exception as e:  # noqa: BLE001 - the browser side is gone anyway
            logger.debug("Shell session kill failed (already ended?): %s", e)


#: Guest path of the system CA bundle the ``trust_host_cas`` patch
#: appends to (host-verified in spike G6b; msb appends too).
GUEST_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"

#: Sandbox label that records the ``trust_host_cas`` boot setting. msb
#: applies the setting at creation only and does not report it back, so
#: the drift check reads this label from the saved config instead of
#: probing the guest bundle (which only the binary flag creates).
TRUST_HOST_CAS_LABEL = "agent-circus.trust-host-cas"

#: Seconds the copy repair execs (``mkdir -p``, stale-symlink cleanup)
#: may take. Both are best-effort: a timed-out repair only logs, and
#: the copy attempt still runs, so a hung guest cannot block the copy
#: forever.
COPY_REPAIR_TIMEOUT_S = 15.0


def _volumes_from_specs(
    mounts: Sequence[tuple[str, str, bool]],
    docker_disk_mib: int | None,
    docker_volume: str | None,
) -> dict[str, Any]:
    """Build the SDK ``volumes`` mapping from agent-circus mount specs.

    :param mounts: ``(host path, guest target, readonly)`` tuples, the
        directory shares and the shadow-mask file binds already split
        (spike G3: a single-file bind works).
    :param docker_disk_mib: Size of the docker data disk in MiB, or
        ``None`` when the sandbox runs without dockerd storage.
    :param docker_volume: Name of the persistent msb volume for the
        docker data root; requires *docker_disk_mib*.
    :returns: Guest target to ``MountConfig`` mapping for
        ``Sandbox.create(volumes=...)``.
    :raises ConfigurationError: If *docker_volume* is set without
        *docker_disk_mib*.
    """
    volumes: dict[str, Any] = {}
    for host, guest, readonly in mounts:
        volumes[guest] = _sdk().Volume.bind(host, readonly=readonly)
    if docker_volume is not None and docker_disk_mib is None:
        raise ConfigurationError(
            f"docker volume {docker_volume!r} needs a docker disk size"
        )
    if docker_disk_mib is not None:
        if docker_volume is not None:
            volumes[_docker_guest_path()] = _sdk().Volume.named(
                docker_volume,
                # Without a mode the SDK requires an existing volume and
                # the first up fails with "volume not found"; the binary
                # --mount-named creates the volume instead.
                mode=_sdk().NamedVolumeMode.ENSURE_EXISTS,
                kind=_sdk().VolumeKind.DISK,
                size_mib=docker_disk_mib,
            )
        else:
            volumes[_docker_guest_path()] = _sdk().Volume.owned(
                kind=_sdk().VolumeKind.DISK, size_mib=docker_disk_mib
            )
    return volumes


def _docker_guest_path() -> str:
    """Return the guest path of the docker data root."""
    from .sandbox import DOCKER_DATA_GUEST_PATH

    return DOCKER_DATA_GUEST_PATH


def _network_from_mode(mode: str | None) -> Any:
    """Build the SDK ``Network`` from a ``--net`` profile string.

    :param mode: Comma-separated profile names (e.g.
        ``"public,private"``); ``None`` or empty sends no network
        setting, so msb keeps its default.
    :returns: The ``Network``, or ``None`` when *mode* is empty.
    :raises ConfigurationError: If a profile name is unknown to the
        SDK, so a mistyped mode fails loudly instead of booting with
        another network shape than the binary backend would.
    """
    if not mode:
        return None
    profiles = []
    for name in mode.split(","):
        name = name.strip()
        try:
            profiles.append(_sdk().NetworkProfile(name))
        except ValueError as e:
            raise ConfigurationError(
                f"Unknown network profile {name!r} in msb.network.mode; "
                "the SDK knows public, private, and host"
            ) from e
    return _sdk().Network.from_profiles(*profiles)


def _ports_from_forwards(
    forwards: Sequence[tuple[str, int, int, str]],
) -> list[Any]:
    """Build the SDK ``PortBinding`` list from forward tuples.

    :param forwards: ``(host, host_port, guest_port, protocol)``
        tuples, the shape the config and the parsers share.
    :returns: Port bindings for ``Sandbox.create(ports=...)``.
    :raises ConfigurationError: If a protocol is not tcp or udp.
    """
    bindings: list[Any] = []
    for host, host_port, guest_port, protocol in forwards:
        if protocol == "tcp":
            bindings.append(_sdk().PortBinding.tcp(host_port, guest_port, bind=host))
        elif protocol == "udp":
            bindings.append(_sdk().PortBinding.udp(host_port, guest_port, bind=host))
        else:
            raise ConfigurationError(
                f"Unknown port protocol {protocol!r}; the SDK knows tcp and udp"
            )
    return bindings


def _image_source(
    reference: str, root_disk_kind: str | None, root_disk_size_mib: int | None
) -> Any:
    """Build the SDK image source for a boot.

    :param reference: OCI image reference.
    :param root_disk_kind: ``"managed"``, ``"flat"``, or ``"tmpfs"``,
        or ``None`` for the image's default root disk.
    :param root_disk_size_mib: Root disk size in MiB (required when
        *root_disk_kind* is set).
    :returns: An ``ImageSource`` for ``Sandbox.create(image=...)``.
    :raises ConfigurationError: If the root disk kind is unknown.
    """
    if root_disk_kind is None:
        return _sdk().Image.oci(reference)
    root_disk_factory = {
        "managed": _sdk().RootDisk.managed,
        "flat": _sdk().RootDisk.flat,
        "tmpfs": _sdk().RootDisk.tmpfs,
    }.get(root_disk_kind)
    if root_disk_factory is None:
        raise ConfigurationError(
            f"Unknown root disk kind {root_disk_kind!r}; the SDK knows "
            "managed, flat, and tmpfs"
        )
    return _sdk().Image.oci(reference, root_disk=root_disk_factory(root_disk_size_mib))


#: Candidate host CA bundle paths, tried in order after SSL_CERT_FILE.
#: The Debian path is the one the guest base image points its CA
#: environment variables at; the others cover the common distros.
CA_BUNDLE_CANDIDATES: tuple[str, ...] = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian/Ubuntu
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora/RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
)


def _host_ca_bundle(environ: Mapping[str, str] | None = None) -> Path:
    """Return the host CA bundle to ship into the guest.

    ``SSL_CERT_FILE`` wins when it is set, then the known distro paths
    in :data:`CA_BUNDLE_CANDIDATES` order. A candidate counts only when
    it can be read, so a stale variable or a missing file falls through
    to the next candidate.

    :param environ: Mapping to read ``SSL_CERT_FILE`` from; defaults to
        :data:`os.environ`.
    :returns: Path of the first readable candidate.
    :raises ConfigurationError: If no candidate is readable.
    """
    source = os.environ if environ is None else environ
    candidates: list[str] = []
    ssl_cert_file = source.get("SSL_CERT_FILE")
    if ssl_cert_file:
        candidates.append(ssl_cert_file)
    candidates.extend(CA_BUNDLE_CANDIDATES)
    for candidate in candidates:
        path = Path(candidate)
        try:
            with open(path, "rb") as bundle:
                bundle.read(1)
        except OSError:
            continue
        return path
    raise ConfigurationError(
        "trust_host_cas needs the host CA bundle. Set SSL_CERT_FILE to "
        "the bundle path, or install one of: " + ", ".join(CA_BUNDLE_CANDIDATES)
    )


def _trust_host_cas_patches(environ: Mapping[str, str] | None = None) -> list[Any]:
    """Build the pre-boot patch that ships the host CA bundle (G6b).

    The patch appends the host bundle to the guest bundle, matching the
    binary ``--trust-host-cas`` behavior (expected: msb appends, so the
    guest ends with the image CAs plus the host CAs; the M8 hashes only
    proved that the former replace differed). A replace would drop the
    image's own CAs.

    :param environ: Mapping for the bundle lookup; defaults to
        :data:`os.environ`.
    :returns: One ``Patch.append`` adding the host bundle to the guest
        system CA bundle, so guest TLS clients trust at least what the
        host trusts.
    :raises ConfigurationError: If no host bundle is readable.
    """
    bundle = _host_ca_bundle(environ)
    return [_sdk().Patch.append(GUEST_CA_BUNDLE, bundle.read_text())]


def _metrics_from_sdk(name: str, sample: Any) -> SandboxMetrics:
    """Convert one native metrics sample into the agent-circus dataclass.

    The native field names come from the installed stub
    (``microsandbox_core/_native.pyi``): ``memory_bytes`` is the guest
    memory in use, and the ``upper_*`` fields describe the writable
    root filesystem. ``cpu_count`` stays ``None``: the bulk SDK report
    carries no CPU count (gap G11), and the dashboard divides by it
    only when reported.

    :param name: Sandbox name the sample belongs to.
    :param sample: Native ``SandboxMetrics`` object.
    :returns: The agent-circus metrics sample, state ``"running"``.
    """
    return SandboxMetrics(
        name=name,
        state="running",
        cpu_percent=sample.cpu_percent,
        cpu_count=None,
        memory_used_bytes=sample.memory_bytes,
        memory_limit_bytes=sample.memory_limit_bytes,
        root_used_bytes=sample.upper_used_bytes,
        root_free_bytes=sample.upper_free_bytes,
    )


def resolve_backend(environ: Mapping[str, str] | None = None) -> BackendName:
    """Read the backend switch from the environment.

    :param environ: Mapping to read; defaults to :data:`os.environ`.
    :returns: ``"sdk"`` or ``"cli"``.
    :raises ConfigurationError: If the variable holds another value.
    """
    source = os.environ if environ is None else environ
    value = source.get(BACKEND_ENV_VAR, "cli")
    if value == "sdk":
        return "sdk"
    if value != "cli":
        raise ConfigurationError(
            f"{BACKEND_ENV_VAR} must be 'sdk' or 'cli', got {value!r}"
        )
    return "cli"


def run_async(awaitable: Coroutine[Any, Any, T]) -> T:
    """Run one gateway operation to completion for a sync caller.

    Each Typer command calls this at most once, at the top, and runs
    all of its gateway operations inside that one event loop. The
    awaitable must come from an agent-circus async function (a gateway
    method); a bare native SDK call such as
    ``microsandbox.Sandbox.list()`` raises ``RuntimeError: no running
    event loop`` when it is created outside a loop (spike G10), which
    is why the native calls stay inside the gateway method bodies.

    :param awaitable: The coroutine to run.
    :returns: The coroutine's result.
    """
    return asyncio.run(awaitable)


def _map_error(operation: str, exc: MicrosandboxError) -> MsbCommandError:
    """Convert an SDK error into the agent-circus error type.

    The message names the failed operation and appends the same
    remediation hint that :meth:`MsbInvoker.run` would show for a
    matching binary failure, so SDK errors stay actionable.

    :param operation: Name of the failed operation, as in
        ``"stop --force"``.
    :param exc: The SDK exception.
    :returns: A :class:`MsbCommandError` carrying the SDK message text.
    """
    message = f"msb {operation} failed: {exc}{remediation_hint(str(exc))}"
    return MsbCommandError(message, returncode=1, stderr=str(exc))


class MsbGateway(Protocol):
    """Async operations the CLI needs, as the migration test seam.

    Fakes implement this protocol and record calls; the SDK
    implementation below is the production backend. Methods return the
    agent-circus dataclasses, not SDK types.
    """

    async def list_sandboxes(
        self, *, running_only: bool = False
    ) -> list[SandboxInfo]: ...

    async def saved_config(self, name: str) -> str: ...

    async def metrics(
        self, *, timeout: float | None = None
    ) -> dict[str, SandboxMetrics]: ...

    async def start(self, name: str) -> None: ...

    async def boot(
        self,
        name: str,
        *,
        image: str,
        memory_mib: int | None = None,
        cpus: int | None = None,
        mounts: Sequence[tuple[str, str, bool]] = (),
        docker_disk_mib: int | None = None,
        docker_volume: str | None = None,
        network_mode: str | None = None,
        ports: Sequence[tuple[str, int, int, str]] = (),
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        root_disk_kind: str | None = None,
        root_disk_size_mib: int | None = None,
        init: str | None = None,
        trust_host_cas: bool = False,
        vsock: Mapping[str, int] | None = None,
    ) -> None: ...

    async def stop(
        self, name: str, *, force: bool = False, timeout: float | None = None
    ) -> None: ...

    async def remove(self, name: str, *, force: bool = False) -> None: ...

    async def exec(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        stdin_bytes: bytes | None = None,
        timeout: float | None = None,
        check: bool = True,
    ) -> ExecOutcome: ...

    async def exec_pass_through(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        timeout: float | None = None,
        stdout: Any = None,
        stderr: Any = None,
    ) -> int: ...

    async def exec_piped(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        stdin: Any = None,
        stdout: Any = None,
        stderr: Any = None,
    ) -> int: ...

    async def attach(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
    ) -> int: ...

    async def open_shell(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        cols: int = 80,
        rows: int = 24,
    ) -> Any: ...

    async def acp_stream(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        stdin: Any = None,
        stdout: Any = None,
        stderr: Any = None,
        observer: Callable[[str, bytes], None] | None = None,
        grace_seconds: float = 5.0,
    ) -> int: ...

    async def copy_file(self, name: str, host_path: str, guest_path: str) -> None: ...

    async def read_log(
        self, name: str, command: Sequence[str], *, timeout: float
    ) -> ExecOutcome: ...

    async def list_volumes(self) -> list[VolumeInfo]: ...

    async def list_images(self) -> list[ImageEntry]: ...

    async def image_exists(self, reference: str) -> bool: ...


class MsbSdkGateway:
    """SDK-backed gateway; the production :class:`MsbGateway`.

    Construct one per command (or per long-running process) and call
    its methods inside one event loop. The constructor pins the
    resolved msb binary into the SDK; this is a process-wide setting,
    so construct the gateway before any other SDK use in the process.
    """

    def __init__(self, binary: Path) -> None:
        """Pin the runtime binary into the SDK for this process.

        The pin is a process-wide setting, so construct the gateway
        before any other SDK use in the process.

        :param binary: Path of the resolved ``msb`` binary.
        """
        set_runtime_msb_path(str(binary))

    async def list_sandboxes(self, *, running_only: bool = False) -> list[SandboxInfo]:
        """List sandboxes, following the ``SandboxPage`` cursor.

        Each entry carries the sandbox's image reference from the saved
        config (``config()["spec"]["image"]``) in
        :attr:`SandboxInfo.raw`, so
        :func:`agent_circus.sandbox.sandbox_image` works for both
        backends. The local runtime reports that image as a tagged
        mapping (``{"Oci": {"reference": ..., "root_disk": ...}}`` for
        an OCI image, ``{"Bind": ...}`` or ``{"Disk": ...}`` for a
        local source); remote sandboxes carry a plain reference
        string. :func:`_image_reference` turns the OCI shapes into the
        reference and returns ``None`` for every other shape, which
        ``sandbox_image()`` reads as "unknown".

        The ``config()`` call runs after the ``running_only`` filter,
        so entries the filter drops cost no extra call. A sandbox that
        is removed between ``Sandbox.list()`` and its ``info()`` or
        ``config()`` call is skipped instead of failing the whole
        listing.

        :param running_only: Keep only sandboxes whose status is
            ``running``.
        :returns: Entries in page order.
        :raises MsbCommandError: If an SDK call fails.
        """
        entries: list[SandboxInfo] = []
        try:
            page: Any = await _sdk().Sandbox.list()
            while True:
                for handle in page.sandboxes:
                    try:
                        info = await handle.info()
                        status_value: str = info["status"].value
                        if running_only and status_value != "running":
                            continue
                        image = _image_reference(
                            (await handle.config())["spec"]["image"]
                        )
                    except SandboxNotFoundError:
                        # The sandbox was removed after Sandbox.list()
                        # saw it; list the rest, not the stale entry.
                        continue
                    created = info.get("created_at")
                    updated = info.get("updated_at")
                    entries.append(
                        SandboxInfo(
                            name=info["name"],
                            status=status_value.capitalize(),
                            id=info.get("id"),
                            created_at=created.timestamp() if created else None,
                            updated_at=updated.timestamp() if updated else None,
                            raw={"image": image},
                        )
                    )
                cursor = page.next_cursor
                if cursor is None:
                    return entries
                page = await _sdk().Sandbox.list_with(cursor=cursor)
        except MicrosandboxError as e:
            raise _map_error("list", e) from e

    async def saved_config(self, name: str) -> str:
        """Return the saved config of a sandbox as an inspect-shaped JSON.

        The SDK's ``config()`` returns the persisted observation with
        the settings under ``spec``. The existing parsers
        (``parse_inspect_bind_mounts``, ``parse_inspect_ports_ordered``,
        and the helpers built on them) read an ``msb inspect`` document
        and take the saved config from its ``config`` key, so this
        method returns ``{"config": <spec>}``. The shapes inside match
        the parsers (host-verified, see
        ``tasks/msb-sdk-spike/RESULTS.md``, gap G1): a mount is
        ``{type: "Bind", host, guest, options, ...}``, a port is
        ``{host_bind, host_port, guest_port, protocol}``. The document
        carries no ``active_config``: the live-config readers stay on
        the binary call (G1 decision).

        :param name: Sandbox name.
        :returns: The JSON document, one line.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            config = await sb.config()
        except MicrosandboxError as e:
            raise _map_error("inspect", e) from e
        spec = config.get("spec") if isinstance(config, dict) else None
        return json.dumps({"config": spec})

    async def metrics(
        self, *, timeout: float | None = None
    ) -> dict[str, SandboxMetrics]:
        """Return one metrics sample per reported sandbox.

        The bulk call reports running sandboxes only: a stopped sandbox
        is absent from the mapping, and the dashboard marks a running
        sandbox without a record as stalled through its
        ``metrics_missing`` hint (gap G11). A sandbox that does not
        answer, a fetch timeout, or a failed call raises instead, so
        the caller can show its metrics failure state.

        :param timeout: Seconds to wait for the bulk report; ``None``
            waits without a limit.
        :returns: Samples by sandbox name.
        :raises MsbCommandError: If the fetch fails or times out.
        """
        try:
            bulk: Any = await asyncio.wait_for(_sdk().all_sandbox_metrics(), timeout)
        except TimeoutError as e:
            raise MsbCommandError("msb metrics timed out", returncode=-1) from e
        except MicrosandboxError as e:
            raise _map_error("metrics", e) from e
        return {name: _metrics_from_sdk(name, sample) for name, sample in bulk.items()}

    async def start(self, name: str) -> None:
        """Start a stopped sandbox, detached so it outlives the command.

        A sandbox that is already running counts as success, like the
        binary ``msb start`` no-op that the ``start`` and ``up``
        commands rely on when a concurrent process started it first.

        :param name: Sandbox name.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            await _sdk().Sandbox.start(name, detached=True)
        except _sdk().SandboxStillRunningError:
            # Already running counts as success, like the binary msb
            # start no-op that up and start rely on.
            logger.info("Sandbox %s is already running; reusing it.", name)
            return
        except MicrosandboxError as e:
            raise _map_error("start", e) from e

    async def boot(
        self,
        name: str,
        *,
        image: str,
        memory_mib: int | None = None,
        cpus: int | None = None,
        mounts: Sequence[tuple[str, str, bool]] = (),
        docker_disk_mib: int | None = None,
        docker_volume: str | None = None,
        network_mode: str | None = None,
        ports: Sequence[tuple[str, int, int, str]] = (),
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        root_disk_kind: str | None = None,
        root_disk_size_mib: int | None = None,
        init: str | None = None,
        trust_host_cas: bool = False,
        vsock: Mapping[str, int] | None = None,
    ) -> None:
        """Create and boot a sandbox, detached so it outlives the command.

        The arguments carry the already-parsed agent-circus settings;
        the mapping to the SDK shapes follows the host-verified spike
        decisions (G2 detach, G3 file binds, G5 root disk, G6 CA patch,
        G7 vsock). The call returns once the runtime accepted the
        sandbox; the boot then continues in the background, like
        ``msb run --detach``.

        :param name: Sandbox name (``agents-<project>``).
        :param image: Image reference to boot.
        :param memory_mib: Memory limit in MiB, or ``None`` for the
            msb default.
        :param cpus: CPU count, or ``None`` for the msb default.
        :param mounts: ``(host path, guest target, readonly)`` tuples:
            the directory shares and the shadow-mask file binds.
        :param docker_disk_mib: Docker data disk size in MiB, or
            ``None`` for no docker storage.
        :param docker_volume: Persistent msb volume name for the docker
            data root; requires *docker_disk_mib*.
        :param network_mode: Comma-separated network profiles (e.g.
            ``"public,private"``); ``None`` or empty keeps the msb
            default.
        :param ports: ``(host, host_port, guest_port, protocol)``
            tuples to publish.
        :param env: Guest environment variables.
        :param workdir: Guest working directory.
        :param root_disk_kind: ``"managed"``, ``"flat"``, or ``"tmpfs"``
            (from the parsed root-disk spec); ``None`` keeps the image's
            default.
        :param root_disk_size_mib: Root disk size in MiB; required when
            *root_disk_kind* is set.
        :param init: Guest init path (the s6-overlay handoff), or
            ``None`` for the msb default.
        :param trust_host_cas: Append the host CA bundle to the guest
            bundle before boot (G6; the binary flag appends too). The
            boot also records the setting as the
            :data:`TRUST_HOST_CAS_LABEL` sandbox label, so the drift
            check can read it from the saved config; the
            ``/.msb/tls/host-cas.pem`` marker file exists only after a
            binary ``--trust-host-cas`` boot.
        :param vsock: Host Unix socket paths to guest port numbers.
        :raises ConfigurationError: If a setting cannot be mapped to
            the SDK (unknown network profile or protocol, a docker
            volume without a size, an unreadable host CA bundle).
        :raises MsbCommandError: If the SDK call fails.
        """
        if root_disk_kind is not None and root_disk_size_mib is None:
            raise ConfigurationError(f"Root disk kind {root_disk_kind!r} needs a size")
        volumes = _volumes_from_specs(mounts, docker_disk_mib, docker_volume)
        network = _network_from_mode(network_mode)
        port_bindings = _ports_from_forwards(ports)
        patches = _trust_host_cas_patches() if trust_host_cas else None
        try:
            await _sdk().Sandbox.create(
                name,
                image=_image_source(image, root_disk_kind, root_disk_size_mib),
                memory=memory_mib,
                cpus=cpus,
                volumes=volumes or None,
                network=network,
                ports=port_bindings or None,
                vsock=dict(vsock) if vsock else None,
                env=dict(env) if env else None,
                workdir=workdir,
                init=init,
                labels={TRUST_HOST_CAS_LABEL: "true" if trust_host_cas else "false"},
                patches=patches,
                detached=True,
            )
        except MicrosandboxError as e:
            raise _map_error("run --detach", e) from e

    async def stop(
        self, name: str, *, force: bool = False, timeout: float | None = None
    ) -> None:
        """Stop a sandbox gracefully, or kill it.

        :param name: Sandbox name.
        :param force: Kill instead of a graceful shutdown (the
            ``--force`` mapping).
        :param timeout: Grace period in seconds for the graceful stop.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            if force:
                await sb.kill()
            else:
                await sb.stop(timeout)
        except MicrosandboxError as e:
            raise _map_error("stop --force" if force else "stop", e) from e

    async def remove(self, name: str, *, force: bool = False) -> None:
        """Remove a sandbox and its state.

        The SDK refuses to remove a running sandbox, so ``force`` stops
        the sandbox first and falls back to a kill when the graceful
        stop fails (the ``remove --force`` mapping).

        :param name: Sandbox name.
        :param force: Stop or kill a running sandbox before removal.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            if force:
                sb: Any = await _sdk().Sandbox.get(name)
                try:
                    await sb.stop(30.0)
                except MicrosandboxError:
                    await sb.kill()
            await _sdk().Sandbox.remove(name)
        except MicrosandboxError as e:
            raise _map_error("remove --force" if force else "remove", e) from e

    async def exec(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        stdin_bytes: bytes | None = None,
        timeout: float | None = None,
        check: bool = True,
    ) -> ExecOutcome:
        """Run one captured guest command and collect its output.

        The guest command's stdin is disconnected from the host
        (``Stdin.null()``), so a probe cannot steal bytes from a
        concurrent stream on the host stdin, exactly like
        :meth:`agent_circus.msb.MsbInvoker.run` connects the child's
        stdin to ``os.devnull``. *stdin_bytes* feeds fixed bytes to the
        guest command instead (``Stdin.bytes``); host stdin stays
        disconnected in both cases. There is no piped-host-stdin mode:
        streaming stdin is the ACP path (Phase 5).

        The command runs without a TTY (``tty=False``), like the
        captured ``msb exec`` calls.

        With ``check=True`` a non-zero exit raises
        :class:`MsbCommandError` with the same message shape as the
        invoker, so callers keep their error text on both backends.
        Probes pass ``check=False`` and read ``exit_code``.

        :param name: Sandbox name.
        :param command: Command and arguments (the list that the argv
            builders carry after the ``--`` separator).
        :param env: Per-execution guest environment overrides.
        :param workdir: Guest working directory.
        :param user: Guest user.
        :param stdin_bytes: Bytes to feed the guest command's stdin, or
            ``None`` to disconnect stdin.
        :param timeout: Seconds the SDK waits for the command; the
            deadline goes into the native ``exec`` call, which stops
            the work itself (no ``wait_for`` around a worker thread).
            Whether a timed-out guest process is killed inside the
            guest is not host-verified yet (Phase 4 check script).
        :param check: Raise on a non-zero exit instead of returning.
        :returns: Exit code, stdout, and stderr as text.
        :raises MsbCommandError: If the SDK call fails, the deadline
            expires, or ``check=True`` and the exit code is non-zero.
        """
        if not command:
            raise ValueError("command must not be empty")
        try:
            sb: Any = await _sdk().Sandbox.get(name)
        except MicrosandboxError as e:
            raise _map_error("exec", e) from e
        return await _exec_on(
            sb,
            name,
            command,
            env=env,
            workdir=workdir,
            user=user,
            stdin_bytes=stdin_bytes,
            timeout=timeout,
            check=check,
        )

    async def exec_pass_through(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        timeout: float | None = None,
        stdout: Any = None,
        stderr: Any = None,
    ) -> int:
        """Run a guest command and write its output out as it arrives.

        The ``exec_stream`` events are written to *stdout* and *stderr*
        (binary streams; the terminal buffers by default) chunk by
        chunk, so a long-running command shows its output live, like
        ``invoker.run(capture_output=False)`` did. The guest stdin is
        disconnected (``Stdin.null()``); streaming host stdin is the
        ACP path (Phase 5).

        :param name: Sandbox name.
        :param command: Command and arguments.
        :param env: Per-execution guest environment overrides.
        :param workdir: Guest working directory.
        :param user: Guest user.
        :param timeout: Seconds the SDK waits for the command; see
            :meth:`exec` for the deadline semantics.
        :param stdout: Binary stream for stdout chunks; defaults to
            :data:`sys.stdout.buffer`.
        :param stderr: Binary stream for stderr chunks; defaults to
            :data:`sys.stderr.buffer`.
        :returns: The guest command's exit code.
        :raises MsbCommandError: If the SDK call fails.
        """
        if not command:
            raise ValueError("command must not be empty")
        out = sys.stdout.buffer if stdout is None else stdout
        err = sys.stderr.buffer if stderr is None else stderr
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            handle: Any = await sb.exec_stream(
                command[0],
                list(command[1:]),
                cwd=workdir,
                user=user,
                env=dict(env) if env else None,
                timeout=timeout,
                stdin=_sdk().Stdin.null(),
            )
            async for event in handle:
                # The event type is a StrEnum member; comparing it with
                # the plain value also matches the test fakes.
                if event.event_type == "stdout" and event.data:
                    out.write(event.data)
                    out.flush()
                elif event.event_type == "stderr" and event.data:
                    err.write(event.data)
                    err.flush()
            code, _success = await handle.wait()
            return int(code)
        except MicrosandboxError as e:
            raise _map_error("exec", e) from e

    async def exec_piped(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        stdin: Any = None,
        stdout: Any = None,
        stderr: Any = None,
    ) -> int:
        """Run a guest command with the host stdin piped through.

        The non-interactive ``agent-circus exec`` path on the sdk
        backend: attach needs a TTY on the host side (it connects the
        terminal to a guest PTY), so a command without one runs as a
        piped ``exec_stream`` session instead. Host stdin is forwarded
        to the guest, the sink closes at EOF, and stdout and stderr
        chunks are written to the host streams as they arrive. The
        guest command runs to its end: there is no grace kill after
        stdin EOF, so a long command with ``</dev/null`` finishes. A
        broken host stdout (nothing can be delivered anymore) kills
        the guest and reports 0. Unlike the cli backend's ``msb exec
        --tty``, the piped mode does not echo the input back (a PTY
        echoes; a pipe does not).

        :param name: Sandbox name.
        :param command: Command and arguments.
        :param env: Per-execution guest environment overrides.
        :param workdir: Guest working directory.
        :param user: Guest user.
        :param stdin: Host stdin (binary); defaults to
            :data:`sys.stdin.buffer`.
        :param stdout: Host stdout (binary); defaults to
            :data:`sys.stdout.buffer`.
        :param stderr: Host stderr (binary); defaults to
            :data:`sys.stderr.buffer`.
        :returns: The guest command's exit code; 0 when the host
            stdout broke.
        :raises MsbCommandError: If the SDK call fails.
        """
        if not command:
            raise ValueError("command must not be empty")
        host_stdin = sys.stdin.buffer if stdin is None else stdin
        host_stdout = sys.stdout.buffer if stdout is None else stdout
        host_stderr = sys.stderr.buffer if stderr is None else stderr
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            handle: Any = await sb.exec_stream(
                command[0],
                list(command[1:]),
                cwd=workdir,
                user=user,
                env=dict(env) if env else None,
                stdin=_sdk().Stdin.pipe(),
            )
        except MicrosandboxError as e:
            raise _map_error("exec", e) from e
        return await _forward_piped_stream(
            handle,
            operation="exec",
            stdin=host_stdin,
            stdout=host_stdout,
            stderr=host_stderr,
            grace_seconds=None,
        )

    async def read_log(
        self, name: str, command: Sequence[str], *, timeout: float
    ) -> ExecOutcome:
        """Run one captured guest command and collect its output.

        The dashboard log reader's view of :meth:`exec`; the method
        exists so the dashboard backend protocol covers both backends
        with one shape.

        :param name: Sandbox name.
        :param command: Command and arguments.
        :param timeout: Seconds the SDK waits for the command.
        :returns: Exit code and output text.
        :raises MsbCommandError: If the SDK call fails.
        """
        return await self.exec(name, command, timeout=timeout, check=False)

    async def attach(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
    ) -> int:
        """Run an interactive guest command on the host terminal.

        The ``msb exec --tty`` analogue (G13): the SDK connects the
        host terminal to a guest PTY, the user interacts, and the call
        returns the guest exit code when the command ends. The host
        stdin and terminal belong to the session, so this method must
        not run inside a command that still needs its own stdin.

        :param name: Sandbox name.
        :param command: Command and arguments.
        :param env: Per-execution guest environment overrides.
        :param workdir: Guest working directory.
        :param user: Guest user.
        :returns: The guest command's exit code.
        :raises MsbCommandError: If the SDK call fails.
        """
        if not command:
            raise ValueError("command must not be empty")
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            code: int = await sb.attach(
                command[0],
                list(command[1:]),
                cwd=workdir,
                user=user,
                env=dict(env) if env else None,
            )
            return int(code)
        except MicrosandboxError as e:
            raise _map_error("exec --tty", e) from e

    async def open_shell(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        cols: int = 80,
        rows: int = 24,
    ) -> ShellSession:
        """Open a browser shell session in the sandbox (G13).

        The webshell PTY proxy replacement: ``exec_stream(tty=True)``
        with a piped stdin. The returned :class:`ShellSession` streams
        the PTY output, takes browser input, resizes the guest
        terminal, and reports the exit code.

        :param name: Sandbox name.
        :param command: Command and arguments (the shell script).
        :param env: Per-execution guest environment overrides.
        :param workdir: Guest working directory.
        :param user: Guest user.
        :param cols: Initial terminal columns (1..1000).
        :param rows: Initial terminal rows (1..500).
        :returns: The running shell session.
        :raises MsbCommandError: If the SDK call fails.
        """
        if not command:
            raise ValueError("command must not be empty")
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            handle: Any = await sb.exec_stream(
                command[0],
                list(command[1:]),
                cwd=workdir,
                user=user,
                env=dict(env) if env else None,
                tty=True,
                stdin=_sdk().Stdin.pipe(),
            )
        except MicrosandboxError as e:
            raise _map_error("exec --tty", e) from e
        return ShellSession(handle, cols, rows)

    async def acp_stream(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
        stdin: Any = None,
        stdout: Any = None,
        stderr: Any = None,
        observer: Callable[[str, bytes], None] | None = None,
        grace_seconds: float = 5.0,
    ) -> int:
        """Run a bidirectional, byte-faithful ACP session (G13).

        The ``msb exec --stream --quiet`` replacement: ``exec_stream``
        with ``Stdin.pipe()``. Host stdin is forwarded verbatim to the
        guest, guest stdout is written to *stdout* chunk by chunk (never
        buffered or re-framed), and guest stderr events go to *stderr* --
        the ACP log file, never the terminal, because the ACP backend
        treats stderr as an error channel.

        The session ends when the guest command exits or, after the
        host stdin reaches EOF, when the grace period expires. On EOF
        the sink is closed so the guest sees EOF, but the output pump
        keeps running: a reply the guest writes after EOF still reaches
        the host (the binary pump behaves the same during its grace
        period). A guest that does not exit within the grace period is
        killed and the session reports 0. A broken host stdout (the
        editor went away) stops the session at once and reports 0.
        Genuine exit codes propagate unchanged. The exit code is read
        from the stream's ``exited`` event; ``handle.wait()`` runs only
        after the stream ended, because both read one shared event
        channel (a concurrent wait consumes the events the output pump
        still needs, which lost the whole session output).

        :param name: Sandbox name.
        :param command: Command and arguments.
        :param env: Per-execution guest environment overrides.
        :param workdir: Guest working directory.
        :param user: Guest user.
        :param stdin: Host stdin (binary); defaults to
            :data:`sys.stdin.buffer`.
        :param stdout: Host stdout (binary); defaults to
            :data:`sys.stdout.buffer`.
        :param stderr: Sink for guest stderr chunks (binary); defaults
            to discarding them.
        :param observer: Optional callback for exact stream chunks,
            called with the direction (``client-to-agent``,
            ``agent-to-client``, ``agent-stderr``).
        :param grace_seconds: Grace period after stdin EOF before the
            guest command is killed.
        :returns: The guest exit code; 0 when the host side vanished.
        :raises MsbCommandError: If the SDK call fails.
        """
        if not command:
            raise ValueError("command must not be empty")
        host_stdin = sys.stdin.buffer if stdin is None else stdin
        host_stdout = sys.stdout.buffer if stdout is None else stdout
        try:
            sb: Any = await _sdk().Sandbox.get(name)
            handle: Any = await sb.exec_stream(
                command[0],
                list(command[1:]),
                cwd=workdir,
                user=user,
                env=dict(env) if env else None,
                stdin=_sdk().Stdin.pipe(),
            )
        except MicrosandboxError as e:
            raise _map_error("exec --stream", e) from e
        return await _forward_piped_stream(
            handle,
            operation="exec --stream",
            stdin=host_stdin,
            stdout=host_stdout,
            stderr=stderr,
            observer=observer,
            grace_seconds=grace_seconds,
        )

    async def copy_file(self, name: str, host_path: str, guest_path: str) -> None:
        """Copy one host file into the guest, the ``msb copy`` analogue.

        Host-verified facts (spike G4): ``fs.copy_from_host`` transfers
        single files only (a host directory raises ``IoError: io error:
        Is a directory``), does not create the guest parent (a missing
        parent raises ``FilesystemError: open: No such file or
        directory``), and normalizes modes to 644, so callers keep
        their chmod-after-copy steps.

        This method creates the guest parent first (``mkdir -p``, best
        effort), copies the file, and on a copy failure removes a stale
        symlink at the destination (an earlier binary ``msb copy`` of a
        host symlink leaves one) and retries once, like
        :func:`agent_circus.cli._copy_into_guest` does on the binary
        path. Guest regular files are never removed. The two repair
        execs carry :data:`COPY_REPAIR_TIMEOUT_S`, so a hung guest
        command cannot block the copy forever; a timed-out repair only
        logs and the copy attempt still runs.

        :param name: Sandbox name.
        :param host_path: Host file to copy.
        :param guest_path: Absolute guest destination path.
        :raises MsbCommandError: If the copy fails after the retry.
        """
        try:
            sb: Any = await _sdk().Sandbox.get(name)
        except MicrosandboxError as e:
            raise _map_error("copy", e) from e
        parent = str(PurePosixPath(guest_path).parent)
        # G4: copy_from_host does not create the parent; mkdir -p is
        # idempotent, so create it before every copy. The timeout keeps
        # a hung guest from blocking the copy forever.
        try:
            await _exec_on(
                sb,
                name,
                ["mkdir", "-p", parent],
                check=False,
                timeout=COPY_REPAIR_TIMEOUT_S,
            )
        except MsbCommandError as e:
            logger.debug("Guest folder creation for %s failed: %s", parent, e)
        try:
            await sb.fs.copy_from_host(host_path, guest_path)
            return
        except MicrosandboxError as first_error:
            logger.debug(
                "Copy of %s to %s failed (%s); removing a stale guest "
                "symlink and retrying",
                host_path,
                guest_path,
                first_error,
            )
        try:
            await _exec_on(
                sb,
                name,
                remove_guest_symlink_command(guest_path),
                check=False,
                timeout=COPY_REPAIR_TIMEOUT_S,
            )
        except MsbCommandError as e:
            logger.debug("Guest symlink cleanup for %s failed: %s", guest_path, e)
        try:
            await sb.fs.copy_from_host(host_path, guest_path)
        except MicrosandboxError as e:
            raise _map_error("copy", e) from e

    async def list_volumes(self) -> list[VolumeInfo]:
        """List the host-level msb volumes.

        :returns: Entries in SDK order.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            handles: Any = await _sdk().Volume.list()
            volumes: list[VolumeInfo] = []
            for handle in handles:
                info = await handle.info()
                volumes.append(
                    VolumeInfo(
                        name=info["name"],
                        kind=str(info["kind"].value),
                        capacity_bytes=info.get("capacity_bytes"),
                    )
                )
            return volumes
        except MicrosandboxError as e:
            raise _map_error("volume list", e) from e

    async def list_images(self) -> list[ImageEntry]:
        """List the locally cached images.

        :returns: Entries in SDK order.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            handles: Any = await _sdk().Image.list()
            return [
                ImageEntry(reference=handle.reference, size_bytes=handle.size_bytes)
                for handle in handles
            ]
        except MicrosandboxError as e:
            raise _map_error("image list", e) from e

    async def image_exists(self, reference: str) -> bool:
        """Return whether an image reference is in the local msb cache.

        The ``msb image inspect`` probe analogue: doctor's composite
        check asks exactly this question. A not-found answer is data
        (the image is missing), not a failure; every other SDK error
        raises, so the caller can report a failed probe.

        :param reference: OCI image reference.
        :returns: ``True`` when the image is in the cache.
        :raises MsbCommandError: If the SDK call fails.
        """
        try:
            await _sdk().Image.inspect(reference)
        except ImageNotFoundError:
            return False
        except MicrosandboxError as e:
            raise _map_error("image inspect", e) from e
        return True


def create_gateway(config_binary: str | None = None) -> MsbSdkGateway:
    """Resolve the msb binary and build the SDK gateway.

    :param config_binary: Explicit binary path from configuration
        (``[msb] binary``).
    :returns: The gateway, pinned to the resolved binary.
    :raises MsbNotFoundError: If no usable binary can be found.
    """
    return MsbSdkGateway(resolve_msb_binary(config_binary))


def sdk_backend_selected(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether the backend switch selects the SDK gateway.

    :param environ: Mapping to read; defaults to :data:`os.environ`.
    :returns: True when ``AGENT_CIRCUS_MSB_BACKEND`` is ``sdk``.
    """
    return resolve_backend(environ) == "sdk"
