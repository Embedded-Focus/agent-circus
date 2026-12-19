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
import os
from collections.abc import Coroutine, Mapping
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

import microsandbox
from microsandbox_core._native import set_runtime_msb_path
from microsandbox_core.errors import MicrosandboxError, SandboxNotFoundError

from .exceptions import ConfigurationError, MsbCommandError
from .images import ImageEntry
from .msb import remediation_hint, resolve_msb_binary
from .sandbox import SandboxInfo, SandboxMetrics, VolumeInfo

#: Values the backend switch accepts during the migration.
BackendName = Literal["sdk", "cli"]

#: Environment variable that selects the backend during the migration.
#: Default ``cli`` until Phase 6; removed together with the switch.
BACKEND_ENV_VAR = "AGENT_CIRCUS_MSB_BACKEND"

T = TypeVar("T")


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


def _sdk() -> Any:
    """Return the SDK module.

    The native classes in ``microsandbox_core._native`` are built at
    runtime from a schema, so a type checker cannot see their
    attributes. All SDK attribute access goes through this accessor,
    whose ``Any`` return type keeps the dynamic surface in one place.
    """
    return microsandbox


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

    async def stop(
        self, name: str, *, force: bool = False, timeout: float | None = None
    ) -> None: ...

    async def remove(self, name: str, *, force: bool = False) -> None: ...

    async def list_volumes(self) -> list[VolumeInfo]: ...

    async def list_images(self) -> list[ImageEntry]: ...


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

        :param name: Sandbox name.
        :raises MsbCommandError: If an SDK call fails.
        """
        try:
            await _sdk().Sandbox.start(name, detached=True)
        except MicrosandboxError as e:
            raise _map_error("start", e) from e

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
