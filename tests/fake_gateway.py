"""A fake :class:`agent_circus.msb_sdk.MsbGateway` for call-site tests.

The fakes return the shapes the host runtime really reports (see
``tasks/msb-sdk-spike/RESULTS.md``), converted into the agent-circus
dataclasses the way the real gateway converts them. Tests configure
results and read the recorded calls.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from agent_circus.images import ImageEntry
from agent_circus.msb_sdk import ExecOutcome
from agent_circus.sandbox import SandboxInfo, SandboxMetrics, VolumeInfo

if TYPE_CHECKING:
    from agent_circus.msb_sdk import MsbGateway


def saved_config_spec(
    *,
    workspace: str | None = "/home/user/project",
    ports: list[tuple[str, int, int, str]] | None = None,
    cpus: int | None = 2,
) -> dict[str, Any]:
    """Return a saved-config spec shaped like the host output (G1).

    :param workspace: Host path of the project-root bind at the
        canonical guest root; ``None`` for no such mount.
    :param ports: Published ports as ``(host, host_port, guest_port,
        protocol)`` tuples; the default publishes one port.
    :param cpus: Value of ``spec.resources.cpus``; ``None`` omits the
        key, which happens for configs the runtime fills differently.
    """
    if ports is None:
        ports = [("127.0.0.1", 7777, 7777, "tcp")]
    mounts = []
    if workspace is not None:
        mounts.append(
            {
                "follow_root_symlinks": False,
                "guest": "/workspace",
                "host": workspace,
                "host_permissions": "private",
                "options": {"nodev": False, "noexec": False, "nosuid": False},
                "quota_mib": None,
                "stat_virtualization": "strict",
                "type": "Bind",
            }
        )
    resources: dict[str, Any] = {
        "max_memory_mib": 2048,
        "memory_mib": 2048,
    }
    if cpus is not None:
        resources = {"cpus": cpus, "max_cpus": cpus, **resources}
    return {
        "image": {
            "Oci": {
                "reference": "ghcr.io/embedded-focus/agent-circus-base:1",
                "root_disk": {"kind": "managed", "size_mib": 4096},
            }
        },
        "mounts": mounts,
        "network": {
            "enabled": True,
            "ports": [
                {
                    "guest_port": guest_port,
                    "host_bind": host,
                    "host_port": host_port,
                    "protocol": protocol,
                }
                for host, host_port, guest_port, protocol in ports
            ],
        },
        "resources": resources,
    }


class FakeGateway:
    """In-memory :class:`MsbGateway` that records lifecycle calls.

    Results are plain attributes; a test sets what its call site reads.
    A ``saved_config`` name without a configured spec raises
    :class:`agent_circus.exceptions.MsbCommandError`, like the real
    gateway does for a sandbox it cannot inspect.
    """

    def __init__(self) -> None:
        """Start with empty results and no recorded calls."""
        self.sandboxes: list[SandboxInfo] = []
        self.saved_config_results: dict[str, dict[str, Any]] = {}
        self.saved_config_errors: dict[str, Exception] = {}
        self.metrics_result: dict[str, SandboxMetrics] = {}
        self.metrics_error: Exception | None = None
        #: When True, metrics() never returns (for timeout tests).
        self.metrics_hang: bool = False
        #: The timeout argument the last metrics() call received.
        self.metrics_timeout_seen: float | None = None
        self.volumes: list[VolumeInfo] = []
        self.images: list[ImageEntry] = []
        self.start_calls: list[str] = []
        #: Recorded boot calls, one dict per ``boot()``.
        self.boot_calls: list[dict[str, Any]] = []
        self.stop_calls: list[tuple[str, bool, float | None]] = []
        self.remove_calls: list[str] = []
        #: Recorded exec calls, one dict per ``exec()``.
        self.exec_calls: list[dict[str, Any]] = []
        #: Outcomes (or exceptions) the next ``exec()`` calls return;
        #: the last entry repeats when the queue runs empty.
        self.exec_results: list[ExecOutcome | Exception] = []
        #: Recorded pass-through exec calls, one dict per call.
        self.pass_through_calls: list[dict[str, Any]] = []
        #: Exit code the ``exec_pass_through()`` calls return.
        self.pass_through_code: int = 0
        #: Bytes written to the pass-through stdout and stderr streams.
        self.pass_through_stdout: bytes = b""
        self.pass_through_stderr: bytes = b""
        #: Recorded piped exec calls, one dict per ``exec_piped()``.
        self.exec_piped_calls: list[dict[str, Any]] = []
        #: Exit code the ``exec_piped()`` calls return.
        self.exec_piped_code: int = 0
        #: Recorded attach calls, one dict per ``attach()``.
        self.attach_calls: list[dict[str, Any]] = []
        #: Recorded copy calls as ``(name, host_path, guest_path)``.
        self.copy_calls: list[tuple[str, str, str]] = []
        #: Exceptions for successive ``copy_file()`` calls; the last one
        #: repeats when the queue runs empty.
        self.copy_errors: list[Exception] = []

    async def list_sandboxes(self, *, running_only: bool = False) -> list[SandboxInfo]:
        """Return the configured entries, filtered when asked."""
        if running_only:
            return [s for s in self.sandboxes if (s.status or "").lower() == "running"]
        return list(self.sandboxes)

    async def saved_config(self, name: str) -> str:
        """Return the configured spec as an inspect-shaped document."""
        if name in self.saved_config_errors:
            raise self.saved_config_errors[name]
        if name not in self.saved_config_results:
            from agent_circus.exceptions import MsbCommandError

            raise MsbCommandError(
                f"msb inspect failed: sandbox {name} not found", returncode=1
            )
        return json.dumps({"config": self.saved_config_results[name]})

    async def metrics(
        self, *, timeout: float | None = None
    ) -> dict[str, SandboxMetrics]:
        """Return the configured samples, or raise the configured error.

        With ``hang=True`` the call sleeps past any timeout, which lets
        a test verify that the caller applies its timeout.
        """
        if self.metrics_error is not None:
            raise self.metrics_error
        self.metrics_timeout_seen = timeout
        if self.metrics_hang:
            # The real gateway bounds the bulk fetch with wait_for;
            # mirror that, so a caller that passes no timeout waits
            # forever and a caller that passes one is interrupted.
            await asyncio.wait_for(asyncio.Event().wait(), timeout)
            raise AssertionError("unreachable: the hanging wait never ends")
        return dict(self.metrics_result)

    async def start(self, name: str) -> None:
        """Record a start call."""
        self.start_calls.append(name)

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
        data_volumes: Sequence[tuple[str, str, int]] = (),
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
        """Record a boot call with its mapped settings."""
        self.boot_calls.append(
            {
                "name": name,
                "image": image,
                "memory_mib": memory_mib,
                "cpus": cpus,
                "mounts": list(mounts),
                "docker_disk_mib": docker_disk_mib,
                "docker_volume": docker_volume,
                "data_volumes": list(data_volumes),
                "network_mode": network_mode,
                "ports": list(ports),
                "env": dict(env or {}),
                "workdir": workdir,
                "root_disk_kind": root_disk_kind,
                "root_disk_size_mib": root_disk_size_mib,
                "init": init,
                "trust_host_cas": trust_host_cas,
                "vsock": dict(vsock or {}),
            }
        )

    async def stop(
        self, name: str, *, force: bool = False, timeout: float | None = None
    ) -> None:
        """Record a stop call."""
        self.stop_calls.append((name, force, timeout))

    async def remove(self, name: str, *, force: bool = False) -> None:
        """Record a remove call."""
        self.remove_calls.append(name)

    def _next_exec_result(self) -> ExecOutcome:
        """Return the next configured exec outcome, or a successful one.

        The first configured entry is served until another one follows
        it, so a test that configures one outcome drives any number of
        calls, and a test that configures several gets them in order.

        :returns: The configured :class:`ExecOutcome`.
        :raises Exception: The configured exception, re-raised.
        """
        if not self.exec_results:
            return ExecOutcome(exit_code=0, stdout="", stderr="")
        result = self.exec_results[0]
        if len(self.exec_results) > 1:
            self.exec_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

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
        """Record the call and return the next configured outcome."""
        self.exec_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": dict(env or {}),
                "workdir": workdir,
                "user": user,
                "stdin_bytes": stdin_bytes,
                "timeout": timeout,
                "check": check,
            }
        )
        return self._next_exec_result()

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
        """Record the call and write the configured bytes to the streams."""
        self.pass_through_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": dict(env or {}),
                "workdir": workdir,
                "user": user,
                "timeout": timeout,
            }
        )
        if stdout is not None and self.pass_through_stdout:
            stdout.write(self.pass_through_stdout)
            stdout.flush()
        if stderr is not None and self.pass_through_stderr:
            stderr.write(self.pass_through_stderr)
            stderr.flush()
        return self.pass_through_code

    async def copy_file(self, name: str, host_path: str, guest_path: str) -> None:
        """Record the call and raise the next configured error."""
        self.copy_calls.append((name, host_path, guest_path))
        if self.copy_errors:
            result = self.copy_errors[0]
            if len(self.copy_errors) > 1:
                self.copy_errors.pop(0)
            raise result

    async def read_log(
        self, name: str, command: Sequence[str], *, timeout: float
    ) -> ExecOutcome:
        """Record the call and return the next configured outcome."""
        self.exec_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": {},
                "workdir": None,
                "user": None,
                "stdin_bytes": None,
                "timeout": timeout,
                "check": False,
            }
        )
        return self._next_exec_result()

    async def attach(
        self,
        name: str,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        user: str | None = None,
    ) -> int:
        """Record the call and return the configured exit code."""
        self.attach_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": dict(env or {}),
                "workdir": workdir,
                "user": user,
            }
        )
        return 0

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
        """Record the call and return the configured exit code."""
        self.exec_piped_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": dict(env or {}),
                "workdir": workdir,
                "user": user,
            }
        )
        return self.exec_piped_code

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
    ) -> Any:
        """Record the call and return ``None`` (sessions are not faked)."""
        self.exec_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": dict(env or {}),
                "workdir": workdir,
                "user": user,
                "stdin_bytes": None,
                "timeout": None,
                "check": False,
            }
        )
        return None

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
        observer: Any = None,
        grace_seconds: float = 5.0,
    ) -> int:
        """Record the call and return the configured exit code."""
        self.exec_calls.append(
            {
                "name": name,
                "command": list(command),
                "env": dict(env or {}),
                "workdir": workdir,
                "user": user,
                "stdin_bytes": None,
                "timeout": None,
                "check": False,
            }
        )
        return self.pass_through_code

    async def list_volumes(self) -> list[VolumeInfo]:
        """Return the configured volumes."""
        return list(self.volumes)

    async def list_images(self) -> list[ImageEntry]:
        """Return the configured images."""
        return list(self.images)

    async def image_exists(self, reference: str) -> bool:
        """Return whether *reference* is among the configured images."""
        return any(entry.reference == reference for entry in self.images)


if TYPE_CHECKING:
    # Static check: the fake must satisfy the protocol, so a test that
    # passes it where a gateway is expected type-checks.
    _protocol_conformance: MsbGateway = FakeGateway()


def sandbox_entry(
    name: str,
    status: str = "Running",
) -> SandboxInfo:
    """Build a gateway list entry with the image the host reports."""
    return SandboxInfo(
        name=name,
        status=status,
        id=f"local:{name}",
        created_at=1700000000.0,
        updated_at=1700000000.0,
        raw={"image": "ghcr.io/embedded-focus/agent-circus-base:1"},
    )
