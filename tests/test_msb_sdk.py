"""Tests for the msb SDK gateway skeleton (Phase 1)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import microsandbox
import pytest
from microsandbox_core.errors import (
    ImageNotFoundError,
    MicrosandboxError,
    SandboxNotFoundError,
)

from agent_circus import msb_sdk
from agent_circus.exceptions import ConfigurationError, MsbCommandError
from agent_circus.exec_ import remove_guest_symlink_command
from agent_circus.images import ImageEntry
from agent_circus.msb_sdk import (
    COPY_REPAIR_TIMEOUT_S,
    ExecOutcome,
    MsbSdkGateway,
    create_gateway,
    run_async,
)
from agent_circus.projects import project_root_mount_sources
from agent_circus.sandbox import (
    DOCKER_DATA_GUEST_PATH,
    SandboxInfo,
    SandboxMetrics,
    VolumeInfo,
    parse_inspect_bind_mounts,
    parse_inspect_ports_ordered,
    sandbox_image,
)

if TYPE_CHECKING:
    from agent_circus.msb_sdk import MsbGateway

    # Static check: the SDK gateway must satisfy the protocol that
    # fakes and later call sites implement against.
    _protocol_conformance: MsbGateway = MsbSdkGateway(Path("/fake/msb"))


class FakeEnum:
    """A fake SDK StrEnum member with a ``value`` attribute."""

    def __init__(self, value: str) -> None:
        self.value = value


class FakeNamespace:
    """Attribute bag standing in for one SDK class surface."""

    def __init__(self, **attrs: Any) -> None:
        self.__dict__.update(attrs)


class FakeExecOutput:
    """A fake SDK ``ExecOutput`` for a completed captured exec."""

    def __init__(
        self,
        *,
        exit_code: int = 0,
        stdout_text: str = "",
        stderr_text: str = "",
    ) -> None:
        self.exit_code = exit_code
        self.stdout_text = stdout_text
        self.stderr_text = stderr_text


class FakeExecSink:
    """A fake SDK ``ExecSink`` recording writes."""

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.closed = False

    async def write(self, data: bytes) -> None:
        self.written.append(data)

    async def close(self) -> None:
        self.closed = True


class FakeExecHandle:
    """A fake SDK ``ExecHandle``: events in order, then ``wait()``.

    :param events: ``(event_type, data)`` pairs emitted by the async
        iteration; the types are the plain event names (the gateway
        compares them case-sensitively with the values).
    :param wait_result: The ``(exit_code, success)`` pair that
        ``wait()`` returns after the events.
    """

    def __init__(
        self,
        events: list[tuple[str, bytes | None]] | None = None,
        wait_result: tuple[int, bool] = (0, True),
    ) -> None:
        self.events = list(events or [])
        self.wait_result = wait_result
        self.sink = FakeExecSink()
        self.resizes: list[tuple[int, int]] = []
        self.killed = False

    def take_stdin(self) -> FakeExecSink:
        return self.sink

    async def resize(self, rows: int, cols: int) -> None:
        self.resizes.append((rows, cols))

    async def kill(self) -> None:
        self.killed = True

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        for event_type, data in self.events:
            # A plain string matches the gateway's comparison and the
            # real StrEnum member, which equals its value.
            yield SimpleNamespace(event_type=event_type, data=data)

    async def wait(self) -> tuple[int, bool]:
        return self.wait_result


class FakeFsOps:
    """A fake SDK ``SandboxFsOps`` recording ``copy_from_host`` calls.

    :param errors: Exceptions for successive copy calls; the last one
        repeats when the queue runs empty.
    """

    def __init__(self, errors: list[Exception] | None = None) -> None:
        self.copy_calls: list[tuple[str, str]] = []
        self.copy_errors = list(errors or [])

    async def copy_from_host(self, host_path: str, guest_path: str) -> None:
        """Record the call and raise the next configured error."""
        self.copy_calls.append((host_path, guest_path))
        if self.copy_errors:
            result = self.copy_errors[0]
            if len(self.copy_errors) > 1:
                self.copy_errors.pop(0)
            raise result


class FakeSandboxHandle:
    """A fake SDK ``Sandbox`` handle: info(), config(), stop(), kill()."""

    def __init__(
        self,
        info: dict[str, Any],
        *,
        config: dict[str, Any] | None = None,
        stop_fails: bool = False,
        kill_fails: bool = False,
        info_error: Exception | None = None,
        config_error: Exception | None = None,
        exec_results: list[FakeExecOutput | Exception] | None = None,
        stream_handles: list[FakeExecHandle | Exception] | None = None,
        fs: FakeFsOps | None = None,
    ) -> None:
        self.info_result = info
        self.config_result = config if config is not None else {"spec": {"image": None}}
        self.stop_fails = stop_fails
        self.kill_fails = kill_fails
        self.info_error = info_error
        self.config_error = config_error
        self.fs = fs if fs is not None else FakeFsOps()
        #: Outcomes (or exceptions) for successive ``exec()`` calls;
        #: the last entry repeats when the queue runs empty.
        self.exec_results = list(exec_results or [])
        #: Handles (or exceptions) for successive ``exec_stream()``
        #: calls; the last entry repeats when the queue runs empty.
        self.stream_handles = list(stream_handles or [])
        #: Exit codes (or exceptions) for successive ``attach()`` calls.
        self.attach_codes: list[int | Exception] = []
        self.exec_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _next(self, queue: list[Any]) -> Any:
        """Return the next configured result, repeating the last one.

        :returns: The next entry, or ``None`` when nothing is
            configured; the callers substitute their defaults.
        """
        if not queue:
            return None
        result = queue[0]
        if len(queue) > 1:
            queue.pop(0)
        return result

    async def exec(
        self, cmd: str, args: list[str] | None = None, **kwargs: Any
    ) -> FakeExecOutput:
        """Record the call and return the next configured outcome."""
        self.calls.append(("exec", (cmd, args)))
        self.exec_calls.append(((cmd, args), kwargs))
        result = self._next(self.exec_results)
        if result is None:
            result = FakeExecOutput()
        if isinstance(result, Exception):
            raise result
        return result

    async def exec_stream(
        self, cmd: str, args: list[str] | None = None, **kwargs: Any
    ) -> FakeExecHandle:
        """Record the call and return the next configured handle."""
        self.calls.append(("exec_stream", (cmd, args)))
        self.exec_calls.append(((cmd, args), kwargs))
        result = self._next(self.stream_handles)
        if result is None:
            result = FakeExecHandle()
        if isinstance(result, Exception):
            raise result
        return result

    async def attach(
        self, cmd: str, args: list[str] | None = None, **kwargs: Any
    ) -> int:
        """Record the call and return the configured exit code."""
        self.calls.append(("attach", (cmd, args)))
        self.exec_calls.append(((cmd, args), kwargs))
        result = self._next(self.attach_codes)
        if result is None:
            return 0
        if isinstance(result, Exception):
            raise result
        return result

    async def info(self) -> dict[str, Any]:
        self.calls.append(("info", ()))
        if self.info_error is not None:
            raise self.info_error
        return self.info_result

    async def config(self) -> dict[str, Any]:
        self.calls.append(("config", ()))
        if self.config_error is not None:
            raise self.config_error
        return self.config_result

    async def stop(self, timeout: float | None = None) -> None:
        self.calls.append(("stop", (timeout,)))
        if self.stop_fails:
            raise FakeError("stop failed")

    async def kill(self) -> None:
        self.calls.append(("kill", ()))
        if self.kill_fails:
            raise FakeError("kill failed")


def sandbox_info(
    name: str,
    status: str,
    *,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    id: str | None = None,
) -> dict[str, Any]:
    """Build a fake SDK ``SandboxInfo`` observation."""
    return {
        "id": id,
        "name": name,
        "status": FakeEnum(status),
        "last_failure_message": None,
        "created_at": created_at,
        "updated_at": updated_at,
    }


class FakePage:
    """A fake SDK ``SandboxPage``.

    :param cursor: The cursor that fetches this page; ``None`` for the
        first page, which ``Sandbox.list()`` returns.
    """

    def __init__(
        self,
        sandboxes: list[FakeSandboxHandle],
        next_cursor: str | None = None,
        *,
        cursor: str | None = None,
    ) -> None:
        self.sandboxes = sandboxes
        self.next_cursor = next_cursor
        self.cursor = cursor


class FakeError(MicrosandboxError):
    """Raised by fakes where the SDK would fail."""


class FakeSdkModule:
    """A fake ``microsandbox`` module recording the gateway's calls.

    Native calls (list, create, remove, ...) are faked explicitly and
    recorded. Everything the fake does not define falls back to the
    real ``microsandbox`` module, whose pure config builders (``Image``,
    ``Volume``, ``Patch``, ``Network``, ``PortBinding``, ``RootDisk``)
    work without a runtime; the boot tests then assert on the real
    builder objects the gateway hands to ``create``.
    """

    def __init__(self) -> None:
        self.pages: list[FakePage] = []
        self.sandboxes: dict[str, FakeSandboxHandle] = {}
        self.volumes: list[dict[str, Any]] = []
        self.images: list[Any] = []
        self.list_with_cursor: str | None = None
        self.start_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.remove_calls: list[str] = []
        self.boot_calls: list[tuple[str, dict[str, Any]]] = []
        #: Bulk metrics result: name -> native-shaped sample object.
        self.metrics_bulk: dict[str, Any] = {}
        self.metrics_error: Exception | None = None
        #: Class surfaces; make_gateway() fills them.
        self.Sandbox = FakeNamespace()
        self.Volume = FakeNamespace()
        self.Image = FakeNamespace()

    def __getattr__(self, name: str) -> Any:
        # Only reached when the attribute is not set: fall back to the
        # real module for the pure builders. The real module is read
        # through sys.modules because monkeypatching msb_sdk.microsandbox
        # (the usual seam) would make this fallback recursive.
        import sys

        real = sys.modules["microsandbox"]
        return getattr(real, name)

    def _page_for(self, cursor: str | None) -> FakePage:
        if cursor is None:
            return self.pages[0]
        for page in self.pages:
            if page.cursor == cursor:
                return page
        raise KeyError(f"no fake page for cursor {cursor!r}")

    def install(self) -> None:
        """Bind the fake operations onto the class surfaces."""

        async def list_static() -> FakePage:
            return self._page_for(None)

        async def list_with_static(**kwargs: Any) -> FakePage:
            self.list_with_cursor = kwargs.get("cursor")
            return self._page_for(kwargs.get("cursor"))

        async def start_static(name: str, *, detached: bool = False) -> None:
            self.start_calls.append(((name,), {"detached": detached}))

        async def get_static(name: str) -> FakeSandboxHandle:
            if name not in self.sandboxes:
                raise FakeError(f"sandbox {name} not found")
            return self.sandboxes[name]

        async def remove_static(name: str) -> None:
            self.remove_calls.append(name)

        self.Sandbox.__dict__.update(
            list=list_static,
            list_with=list_with_static,
            start=start_static,
            get=get_static,
            remove=remove_static,
        )

        async def volume_list_static() -> list[Any]:
            class Handle:
                def __init__(self, data: dict[str, Any]) -> None:
                    self.data = data

                async def info(self) -> dict[str, Any]:
                    return self.data

            return [Handle(v) for v in self.volumes]

        real = msb_sdk.microsandbox
        self.Volume.__dict__.update(
            list=volume_list_static,
            bind=real.Volume.bind,
            named=real.Volume.named,
            owned=real.Volume.owned,
        )
        self.VolumeKind = real.VolumeKind
        self.SandboxStillRunningError = real.SandboxStillRunningError

        async def image_list_static() -> list[Any]:
            return self.images

        self.Image.__dict__.update(list=image_list_static, oci=real.Image.oci)
        self.RootDisk = real.RootDisk
        self.Network = real.Network
        self.NetworkProfile = real.NetworkProfile
        self.PortBinding = real.PortBinding
        self.Patch = real.Patch

        async def all_sandbox_metrics_static() -> dict[str, Any]:
            if self.metrics_error is not None:
                raise self.metrics_error
            return self.metrics_bulk

        self.__dict__["all_sandbox_metrics"] = all_sandbox_metrics_static


def make_fake_sdk(*, pages: list[FakePage] | None = None) -> FakeSdkModule:
    """Build a fake SDK module with its fake operations bound."""
    sdk = FakeSdkModule()
    sdk.pages = pages or []
    sdk.install()
    return sdk


def saved_config_document() -> dict[str, Any]:
    """Return a saved config spec shaped like the host output (G1).

    One project-root bind at the canonical guest root and one
    published port, exactly as RESULTS.md records them.
    """
    return {
        "image": {
            "Oci": {
                "reference": "ghcr.io/embedded-focus/agent-circus-base:1",
                "root_disk": {"kind": "managed", "size_mib": 4096},
            }
        },
        "mounts": [
            {
                "follow_root_symlinks": False,
                "guest": "/workspace",
                "host": "/home/user/project",
                "host_permissions": "private",
                "options": {"nodev": False, "noexec": False, "nosuid": False},
                "quota_mib": None,
                "stat_virtualization": "strict",
                "type": "Bind",
            }
        ],
        "network": {
            "enabled": True,
            "ports": [
                {
                    "guest_port": 7777,
                    "host_bind": "127.0.0.1",
                    "host_port": 7777,
                    "protocol": "tcp",
                }
            ],
        },
    }


def native_metrics_sample() -> SimpleNamespace:
    """Return a metrics object with the fields of the native stub."""
    return SimpleNamespace(
        cpu_percent=12.5,
        vcpu_time_ns=1,
        memory_bytes=1000,
        memory_available_bytes=None,
        memory_host_resident_bytes=None,
        memory_limit_bytes=2000,
        disk_read_bytes=0,
        disk_write_bytes=0,
        net_rx_bytes=0,
        net_tx_bytes=0,
        upper_used_bytes=300,
        upper_free_bytes=400,
        upper_host_allocated_bytes=None,
        uptime_ms=5,
        timestamp_ms=1.0,
    )


def make_gateway(monkeypatch: pytest.MonkeyPatch, sdk: FakeSdkModule) -> MsbSdkGateway:
    """Build a gateway bound to *sdk*, with a fake binary pin."""
    monkeypatch.setattr(msb_sdk, "microsandbox", sdk, raising=True)
    recorded: list[str] = []
    monkeypatch.setattr(msb_sdk, "set_runtime_msb_path", recorded.append, raising=True)
    gateway = MsbSdkGateway(Path("/fake/msb"))
    assert recorded == ["/fake/msb"]
    return gateway


class TestRunAsync:
    def test_run_async_returns_the_coroutine_result(self) -> None:
        async def operation() -> int:
            return 42

        assert run_async(operation()) == 42


class TestListSandboxes:
    def test_list_follows_the_page_cursor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page1 = FakePage(
            [FakeSandboxHandle(sandbox_info("a", "running"))], next_cursor="c2"
        )
        page2 = FakePage(
            [FakeSandboxHandle(sandbox_info("b", "stopped"))],
            next_cursor=None,
            cursor="c2",
        )
        sdk = make_fake_sdk(pages=[page1, page2])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert sdk.list_with_cursor == "c2"
        assert [e.name for e in entries] == ["a", "b"]

    def test_list_follows_three_pages_in_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page1 = FakePage(
            [FakeSandboxHandle(sandbox_info("a", "running"))], next_cursor="c2"
        )
        page2 = FakePage(
            [FakeSandboxHandle(sandbox_info("b", "running"))],
            next_cursor="c3",
            cursor="c2",
        )
        page3 = FakePage(
            [FakeSandboxHandle(sandbox_info("c", "running"))],
            next_cursor=None,
            cursor="c3",
        )
        sdk = make_fake_sdk(pages=[page1, page2, page3])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert [e.name for e in entries] == ["a", "b", "c"]

    def test_list_converts_sdk_fields_to_agent_circus_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        created = datetime(2026, 12, 19, 8, 0, 0, tzinfo=UTC)
        handle = FakeSandboxHandle(
            sandbox_info(
                "a", "running", created_at=created, updated_at=created, id="x:1"
            )
        )
        sdk = make_fake_sdk(pages=[FakePage([handle])])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert entries == [
            SandboxInfo(
                name="a",
                status="Running",
                id="x:1",
                created_at=created.timestamp(),
                updated_at=created.timestamp(),
                raw={"image": None},
            )
        ]

    def test_list_entry_image_maps_the_oci_mapping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The shape the local runtime reports (RESULTS.md, gap G1).
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            config={
                "spec": {
                    "image": {
                        "Oci": {
                            "reference": ("ghcr.io/embedded-focus/agent-circus-base:1"),
                            "root_disk": {"kind": "managed", "size_mib": 4096},
                        }
                    }
                }
            },
        )
        sdk = make_fake_sdk(pages=[FakePage([handle])])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert entries[0].raw["image"] == ("ghcr.io/embedded-focus/agent-circus-base:1")
        assert sandbox_image(entries[0]) == (
            "ghcr.io/embedded-focus/agent-circus-base:1"
        )

    def test_list_entry_image_keeps_a_plain_reference_string(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Remote sandboxes report the image as a plain string.
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            config={"spec": {"image": "ghcr.io/example/base:1"}},
        )
        sdk = make_fake_sdk(pages=[FakePage([handle])])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert sandbox_image(entries[0]) == "ghcr.io/example/base:1"

    def test_list_entry_image_returns_none_for_a_non_oci_mapping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A bind source names no OCI reference; the parser reads the
        # entry as "unknown", like the binary backend does.
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            config={"spec": {"image": {"Bind": {"path": "/srv/rootfs"}}}},
        )
        sdk = make_fake_sdk(pages=[FakePage([handle])])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert entries[0].raw["image"] is None
        assert sandbox_image(entries[0]) is None

    def test_list_skips_a_sandbox_removed_during_listing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        removed_before_info = FakeSandboxHandle(
            sandbox_info("gone", "running"),
            info_error=SandboxNotFoundError("sandbox gone not found"),
        )
        removed_before_config = FakeSandboxHandle(
            sandbox_info("also-gone", "running"),
            config_error=SandboxNotFoundError("sandbox also-gone not found"),
        )
        staying = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk = make_fake_sdk(
            pages=[FakePage([removed_before_info, removed_before_config, staying])]
        )
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert [e.name for e in entries] == ["a"]

    def test_list_fails_when_an_info_call_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broken = FakeSandboxHandle(
            sandbox_info("a", "running"), info_error=FakeError("info failed")
        )
        sdk = make_fake_sdk(pages=[FakePage([broken])])
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb list failed: info failed"):
            run_async(gateway.list_sandboxes())

    def test_list_running_only_drops_stopped_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running = FakeSandboxHandle(sandbox_info("a", "running"))
        stopped = FakeSandboxHandle(sandbox_info("b", "stopped"))
        page = FakePage([running, stopped])
        sdk = make_fake_sdk(pages=[page])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes(running_only=True))

        assert [e.name for e in entries] == ["a"]
        # The filter runs before config(), so the dropped entry costs
        # no extra call.
        assert ("config", ()) not in stopped.calls

    def test_list_maps_sdk_errors_to_msb_command_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def failing_list() -> FakePage:
            raise FakeError("runtime unreachable")

        sdk.Sandbox.__dict__["list"] = failing_list
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb list failed") as excinfo:
            run_async(gateway.list_sandboxes())
        assert "runtime unreachable" in str(excinfo.value)

    def test_error_message_carries_the_remediation_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def failing_list() -> FakePage:
            raise FakeError("storage directory is not private to the user")

        sdk.Sandbox.__dict__["list"] = failing_list
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError) as excinfo:
            run_async(gateway.list_sandboxes())

        message = str(excinfo.value)
        assert message.startswith("msb list failed: ")
        assert "storage directory is not private to the user" in message
        assert "Hint: A msb storage directory" in message

    def test_error_message_carries_the_incomplete_runtime_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def failing_list() -> FakePage:
            raise FakeError("/fake/bin/msb has no matching libkrunfw")

        sdk.Sandbox.__dict__["list"] = failing_list
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError) as excinfo:
            run_async(gateway.list_sandboxes())

        message = str(excinfo.value)
        assert "Hint: Put the matching libkrunfw" in message
        assert "unset MSB_PATH" in message


class TestSavedConfig:
    def test_saved_config_feeds_the_inspect_parsers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            config={"spec": saved_config_document()},
        )
        sdk = make_fake_sdk()
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        document = run_async(gateway.saved_config("a"))

        # The document must carry the host-verified spec shapes under
        # the "config" key the msb inspect readers expect.
        assert parse_inspect_bind_mounts(document) == [
            ("/home/user/project", "/workspace")
        ]
        assert parse_inspect_ports_ordered(document) == [
            ("127.0.0.1", 7777, 7777, "tcp")
        ]
        sources = project_root_mount_sources(parse_inspect_bind_mounts(document))
        assert sources == ["/home/user/project"]

    def test_saved_config_omits_active_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handle = FakeSandboxHandle(sandbox_info("a", "running"), config={"spec": {}})
        sdk = make_fake_sdk()
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        document = run_async(gateway.saved_config("a"))

        assert "active_config" not in json.loads(document)

    def test_saved_config_maps_sdk_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def failing_get(name: str) -> FakeSandboxHandle:
            raise FakeError("get failed")

        sdk.Sandbox.__dict__["get"] = failing_get
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb inspect failed"):
            run_async(gateway.saved_config("a"))


class TestMetrics:
    def test_metrics_converts_the_native_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        sdk.metrics_bulk = {"a": native_metrics_sample()}
        gateway = make_gateway(monkeypatch, sdk)

        metrics = run_async(gateway.metrics())

        assert metrics == {
            "a": SandboxMetrics(
                name="a",
                state="running",
                cpu_percent=12.5,
                cpu_count=None,
                memory_used_bytes=1000,
                memory_limit_bytes=2000,
                root_used_bytes=300,
                root_free_bytes=400,
            )
        }

    def test_metrics_maps_sdk_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        sdk.metrics_error = FakeError("metrics failed")
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb metrics failed"):
            run_async(gateway.metrics())

    def test_metrics_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()

        async def slow_bulk() -> dict[str, Any]:
            import asyncio as asyncio_module

            await asyncio_module.Event().wait()
            return {}

        sdk.__dict__["all_sandbox_metrics"] = slow_bulk
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb metrics timed out"):
            run_async(gateway.metrics(timeout=0.01))


class TestLifecycle:
    def test_start_passes_detached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)
        run_async(gateway.start("a"))
        assert sdk.start_calls == [(("a",), {"detached": True})]

    def test_start_treats_an_already_running_sandbox_as_success(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """msb start is a no-op when running; the SDK errors instead.

        up and start rely on the no-op, so the gateway maps the SDK's
        SandboxStillRunningError to a logged success.
        """
        sdk = make_fake_sdk()

        async def failing_start(name: str, *, detached: bool = False) -> None:
            raise sdk.SandboxStillRunningError(
                "sandbox still running: cannot start sandbox 'a': already running"
            )

        sdk.Sandbox.__dict__["start"] = failing_start
        gateway = make_gateway(monkeypatch, sdk)

        with caplog.at_level(logging.INFO, logger="agent_circus.msb_sdk"):
            run_async(gateway.start("a"))

        assert any("already running" in r.message for r in caplog.records)

    def test_start_maps_other_sdk_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()

        async def failing_start(name: str, *, detached: bool = False) -> None:
            raise FakeError("start refused")

        sdk.Sandbox.__dict__["start"] = failing_start
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb start failed"):
            run_async(gateway.start("a"))

    def test_stop_graceful_calls_stop_with_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.stop("a", timeout=45.0))

        assert [("stop", (45.0,))] == [c for c in handle.calls if c[0] == "stop"]

    def test_stop_unknown_sandbox_raises_msb_command_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb stop failed") as excinfo:
            run_async(gateway.stop("ghost"))
        assert "sandbox ghost not found" in str(excinfo.value)

    def test_stop_force_kills(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.stop("a", force=True))

        assert [("kill", ())] == [c for c in handle.calls if c[0] == "kill"]

    def test_remove_force_stops_then_removes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.remove("a", force=True))

        assert any(c[0] == "stop" for c in handle.calls)
        assert sdk.remove_calls == ["a"]

    def test_remove_force_falls_back_to_kill_when_stop_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"), stop_fails=True)
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.remove("a", force=True))

        assert any(c[0] == "kill" for c in handle.calls)
        assert sdk.remove_calls == ["a"]

    def test_remove_force_raises_when_stop_and_kill_fail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stop_fails=True, kill_fails=True
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb remove --force failed"):
            run_async(gateway.remove("a", force=True))

        assert any(c[0] == "kill" for c in handle.calls)
        assert sdk.remove_calls == []

    def test_remove_without_force_does_not_touch_the_sandbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "stopped"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.remove("a"))

        assert handle.calls == []
        assert sdk.remove_calls == ["a"]


class TestExec:
    def test_exec_passes_the_command_and_returns_the_outcome(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            exec_results=[
                FakeExecOutput(exit_code=0, stdout_text="out", stderr_text="")
            ],
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        outcome = run_async(gateway.exec("a", ["docker", "info"]))

        assert handle.exec_calls[0][0] == ("docker", ["info"])
        assert outcome == ExecOutcome(exit_code=0, stdout="out", stderr="")

    def test_exec_sends_stdin_null_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Host stdin stays disconnected, like the invoker's DEVNULL."""
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), exec_results=[FakeExecOutput()]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.exec("a", ["cat", "/proc/1/comm"]))

        ((_, kwargs),) = [(args, kw) for args, kw in handle.exec_calls]
        assert kwargs["stdin"] == microsandbox.Stdin.null()

    def test_exec_sends_stdin_bytes_when_given(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), exec_results=[FakeExecOutput()]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.exec("a", ["cat"], stdin_bytes=b"payload"))

        ((_, kwargs),) = [(args, kw) for args, kw in handle.exec_calls]
        assert kwargs["stdin"] == microsandbox.Stdin.bytes(b"payload")

    def test_exec_passes_env_workdir_user_and_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), exec_results=[FakeExecOutput()]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(
            gateway.exec(
                "a",
                ["sh", "-c", "true"],
                env={"FOO": "bar"},
                workdir="/tmp",
                user="node",
                timeout=12.5,
            )
        )

        ((_, kwargs),) = [(args, kw) for args, kw in handle.exec_calls]
        assert kwargs["env"] == {"FOO": "bar"}
        assert kwargs["cwd"] == "/tmp"
        assert kwargs["user"] == "node"
        assert kwargs["timeout"] == pytest.approx(12.5)

    def test_exec_check_raises_the_invoker_message_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            exec_results=[FakeExecOutput(exit_code=3, stderr_text="boom\n")],
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError) as excinfo:
            run_async(gateway.exec("a", ["false"]))

        assert "msb exec a failed with exit code 3: boom" in str(excinfo.value)
        assert excinfo.value.returncode == 3
        assert excinfo.value.stderr == "boom\n"

    def test_exec_check_false_returns_the_exit_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A probe reads exit_code instead of raising."""
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            exec_results=[FakeExecOutput(exit_code=1, stderr_text="no")],
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        outcome = run_async(gateway.exec("a", ["docker", "info"], check=False))

        assert outcome.exit_code == 1

    def test_exec_maps_sdk_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), exec_results=[FakeError("exec refused")]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb exec failed"):
            run_async(gateway.exec("a", ["true"]))

    def test_exec_rejects_an_empty_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(ValueError, match="empty"):
            run_async(gateway.exec("a", []))


class TestExecPassThrough:
    def test_pass_through_writes_events_and_returns_the_exit_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            stream_handles=[
                FakeExecHandle(
                    [
                        ("stdout", b"OUT1\n"),
                        ("stderr", b"ERR1\n"),
                        ("stdout", b"OUT2\n"),
                    ],
                    wait_result=(7, False),
                )
            ],
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)
        out = io.BytesIO()
        err = io.BytesIO()

        code = run_async(
            gateway.exec_pass_through("a", ["tail", "-F", "x"], stdout=out, stderr=err)
        )

        assert code == 7
        assert out.getvalue() == b"OUT1\nOUT2\n"
        assert err.getvalue() == b"ERR1\n"
        ((args, kwargs),) = handle.exec_calls
        assert args == ("tail", ["-F", "x"])
        assert kwargs["stdin"] == microsandbox.Stdin.null()

    def test_pass_through_defaults_to_the_terminal_streams(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsysbinary: pytest.CaptureFixture[bytes],
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            stream_handles=[
                FakeExecHandle([("stdout", b"live\n")], wait_result=(0, True))
            ],
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        code = run_async(gateway.exec_pass_through("a", ["sh", "-c", "echo live"]))

        assert code == 0
        assert capsysbinary.readouterr().out == b"live\n"

    def test_pass_through_maps_sdk_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stream_handles=[FakeError("stream refused")]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb exec failed"):
            run_async(gateway.exec_pass_through("a", ["true"]))

    def test_pass_through_rejects_an_empty_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(ValueError, match="empty"):
            run_async(gateway.exec_pass_through("a", []))


class TestCopyFile:
    def test_copy_creates_the_parent_then_copies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.copy_file("a", "/host/file", "/root/.config/app.conf"))

        assert handle.exec_calls[0][0] == ("mkdir", ["-p", "/root/.config"])
        assert handle.fs.copy_calls == [("/host/file", "/root/.config/app.conf")]

    def test_copy_retries_once_after_removing_a_stale_symlink(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An earlier binary msb copy leaves a symlink; remove and retry."""

        class FailOnceFsOps(FakeFsOps):
            """Copy calls that fail once, then succeed."""

            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            async def copy_from_host(self, host_path: str, guest_path: str) -> None:
                self.copy_calls.append((host_path, guest_path))
                if not self.failed:
                    self.failed = True
                    raise FakeError("open: File exists")

        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"), fs=FailOnceFsOps())
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.copy_file("a", "/host/link-target", "/root/x"))

        # Flatten the recorded (cmd, args) pairs into command lists.
        commands = [[cmd, *args] for (cmd, args), _kwargs in handle.exec_calls]
        assert commands[0] == ["mkdir", "-p", "/root"]
        assert commands[1] == remove_guest_symlink_command("/root/x")
        assert len(handle.fs.copy_calls) == 2

    def test_copy_raises_after_the_second_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            fs=FakeFsOps(errors=[FakeError("first"), FakeError("second")]),
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb copy failed"):
            run_async(gateway.copy_file("a", "/host/f", "/root/f"))

        assert len(handle.fs.copy_calls) == 2

    def test_copy_continues_when_the_parent_mkdir_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"),
            exec_results=[FakeError("mkdir refused")],
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.copy_file("a", "/host/f", "/root/f"))

        assert handle.fs.copy_calls == [("/host/f", "/root/f")]

    def test_copy_bounds_the_repair_execs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The mkdir and symlink-cleanup execs carry the repair timeout."""

        class FailOnceFsOps(FakeFsOps):
            """Copy calls that fail once, then succeed."""

            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            async def copy_from_host(self, host_path: str, guest_path: str) -> None:
                self.copy_calls.append((host_path, guest_path))
                if not self.failed:
                    self.failed = True
                    raise FakeError("open: File exists")

        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"), fs=FailOnceFsOps())
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.copy_file("a", "/host/f", "/root/f"))

        timeouts = [kwargs["timeout"] for _args, kwargs in handle.exec_calls]
        assert timeouts == [
            pytest.approx(COPY_REPAIR_TIMEOUT_S),
            pytest.approx(COPY_REPAIR_TIMEOUT_S),
        ]

    def test_copy_maps_a_sandbox_get_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb copy failed"):
            run_async(gateway.copy_file("missing", "/host/f", "/root/f"))


class TestAttach:
    def test_attach_passes_the_command_and_returns_the_exit_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        handle.attach_codes = [7]
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        code = run_async(gateway.attach("a", ["bash"]))

        assert code == 7
        assert handle.calls == [("attach", ("bash", []))]

    def test_attach_passes_env_workdir_and_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(
            gateway.attach(
                "a", ["bash"], env={"TERM": "xterm"}, workdir="/tmp", user="node"
            )
        )

        ((_, kwargs),) = [(args, kw) for args, kw in handle.exec_calls]
        assert kwargs["env"] == {"TERM": "xterm"}
        assert kwargs["cwd"] == "/tmp"
        assert kwargs["user"] == "node"

    def test_attach_maps_sdk_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        handle.attach_codes = [FakeError("attach refused")]
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb exec --tty failed"):
            run_async(gateway.attach("a", ["bash"]))

    def test_attach_rejects_an_empty_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(ValueError, match="empty"):
            run_async(gateway.attach("a", []))


class TestOpenShell:
    def test_open_shell_streams_tty_with_piped_stdin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        shell_handle = FakeExecHandle([("stdout", b"ready")], wait_result=(0, True))
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stream_handles=[shell_handle]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        session = run_async(
            gateway.open_shell("a", ["sh", "-c", "exec bash"], cols=120, rows=40)
        )

        ((args, kwargs),) = [(args, kw) for args, kw in handle.exec_calls]
        assert args == ("sh", ["-c", "exec bash"])
        assert kwargs["tty"] is True
        assert kwargs["stdin"] == microsandbox.Stdin.pipe()
        # The session streams the output and applies the initial size.
        assert run_async(session.read()) == b"ready"
        assert shell_handle.resizes == [(40, 120)]

    def test_shell_session_write_resize_wait_terminate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        shell_handle = FakeExecHandle([("stdout", b"out1")], wait_result=(5, False))
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stream_handles=[shell_handle]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)
        session = run_async(gateway.open_shell("a", ["sh", "-c", "exec bash"]))

        run_async(session.write(b"ls\r"))
        run_async(session.resize(100, 30))
        assert shell_handle.sink.written == [b"ls\r"]
        # The default size first, then the browser resize.
        assert shell_handle.resizes == [(24, 80), (30, 100)]
        assert run_async(session.read()) == b"out1"
        assert run_async(session.read()) == b""  # events exhausted
        assert run_async(session.wait()) == 5
        run_async(session.terminate())
        assert shell_handle.killed

    def test_shell_session_read_ends_at_the_exited_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        shell_handle = FakeExecHandle([("exited", b"")], wait_result=(0, True))
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stream_handles=[shell_handle]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)
        session = run_async(gateway.open_shell("a", ["sh", "-c", "exec bash"]))

        assert run_async(session.read()) == b""

    def test_shell_session_terminate_is_idempotent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        shell_handle = FakeExecHandle([], wait_result=(0, True))
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stream_handles=[shell_handle]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)
        session = run_async(gateway.open_shell("a", ["sh", "-c", "exec bash"]))

        run_async(session.terminate())
        run_async(session.terminate())

        assert shell_handle.killed


class FakeAcpHandle:
    """A fake SDK ``ExecHandle`` for the ACP pump tests.

    Feeds the configured events to the async iteration, records the
    sink writes, and answers ``wait()`` immediately.

    The event list models the real handle's one shared event channel:
    ``wait()`` consumes every event the iteration has not read yet, so
    a ``wait()`` that runs while the output pump iterates steals the
    remaining events (the session output loss this guards against).

    :param events: ``(event_type, data)`` pairs, or
        ``(event_type, data, code)`` triples for terminal events, for
        the output pump.
    :param wait_result: The ``(exit_code, success)`` pair for ``wait()``.
    """

    def __init__(
        self,
        events: list[tuple[Any, ...]] | None = None,
        wait_result: tuple[int, bool] = (0, True),
    ) -> None:
        self.events = list(events or [])
        self.wait_result = wait_result
        self._next_event_index = 0
        self.sink = FakeExecSink()
        self.killed = False
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def take_stdin(self) -> FakeExecSink:
        return self.sink

    async def kill(self) -> None:
        self.killed = True

    def _take_event(self) -> tuple[Any, ...] | None:
        """Pop the next queued event, or ``None`` when the channel is empty."""
        if self._next_event_index < len(self.events):
            event = self.events[self._next_event_index]
            self._next_event_index += 1
            return event
        return None

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        while (event := self._take_event()) is not None:
            yield SimpleNamespace(
                event_type=event[0],
                data=event[1],
                code=event[2] if len(event) > 2 else None,
            )

    async def wait(self) -> tuple[int, bool]:
        # One shared channel: drain the events the iteration has not
        # read yet, then report the exit code.
        while self._take_event() is not None:
            pass
        return self.wait_result


def acp_sdk(
    monkeypatch: pytest.MonkeyPatch,
    events: list[tuple[Any, ...]],
    wait_result: tuple[int, bool] = (0, True),
) -> tuple[MsbSdkGateway, FakeAcpHandle, FakeSandboxHandle]:
    """Build a gateway whose sandbox streams the given ACP events.

    :param monkeypatch: Pytest monkeypatch helper.
    :param events: Events the fake handle emits.
    :param wait_result: The handle's ``wait()`` result.
    :returns: The gateway, the fake exec handle, and the sandbox handle.
    """
    sdk = make_fake_sdk()
    acp_handle = FakeAcpHandle(events, wait_result)

    class Handle2(FakeSandboxHandle):
        async def exec_stream(self, cmd, args=None, **kwargs):
            self.calls.append(("exec_stream", (cmd, args)))
            self.exec_calls.append(((cmd, args), kwargs))
            return acp_handle

    handle = Handle2(sandbox_info("a", "running"))
    sdk.sandboxes["a"] = handle
    gateway = make_gateway(monkeypatch, sdk)
    return gateway, acp_handle, handle


class EofReplyHandle:
    """A fake SDK handle that replies only after the stdin sink closes.

    Simulates an agent that reads the whole request before it answers:
    the stdout event and the exit code come only after
    ``take_stdin().close()``.
    """

    def __init__(self, reply: bytes = b"late reply\n", code: int = 4) -> None:
        self.sink = FakeExecSink()
        self.reply = reply
        self.code = code
        self.killed = False

    def take_stdin(self) -> FakeExecSink:
        return self.sink

    async def kill(self) -> None:
        self.killed = True

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        while not self.sink.closed:
            await asyncio.sleep(0.005)
        yield SimpleNamespace(event_type="stdout", data=self.reply)

    async def wait(self) -> tuple[int, bool]:
        while not self.sink.closed:
            await asyncio.sleep(0.005)
        return (self.code, True)


class HungGuestHandle:
    """A fake SDK handle whose guest never exits and emits nothing.

    The output iteration stays pending forever and ``wait()`` never
    answers, so only the grace period can end the session.
    """

    def __init__(self) -> None:
        self.sink = FakeExecSink()
        self.killed = False

    def take_stdin(self) -> FakeExecSink:
        return self.sink

    async def kill(self) -> None:
        self.killed = True

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        # The guest never emits output; the iteration stays pending
        # until the session cancels it.
        await asyncio.sleep(300)
        yield b""  # pragma: no cover - never reached

    async def wait(self) -> tuple[int, bool]:
        await asyncio.sleep(300)
        return (0, True)  # pragma: no cover - never reached


class BrokenStdout:
    """A host stdout that raises on the first write."""

    def __init__(self) -> None:
        self.writes = 0

    def write(self, data: bytes) -> None:
        self.writes += 1
        raise BrokenPipeError("the editor went away")

    def flush(self) -> None:
        pass


class SlowStdoutHandle:
    """A fake SDK handle that breaks the host stdout during the grace loop.

    The output event is emitted only after the stdin sink closed (the
    guest replies after EOF), and ``wait()`` stays pending for a long
    time, so the host stdout write fails while the grace loop runs and
    the guest is still alive.
    """

    def __init__(self) -> None:
        self.sink = FakeExecSink()
        self.killed = False

    def take_stdin(self) -> FakeExecSink:
        return self.sink

    async def kill(self) -> None:
        self.killed = True

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        while not self.sink.closed:
            await asyncio.sleep(0.005)
        # The write of this event raises BrokenPipeError in the host
        # stdout, during the grace loop.
        yield SimpleNamespace(event_type="stdout", data=b"late\n")
        yield SimpleNamespace(event_type="exited", data=b"")

    async def wait(self) -> tuple[int, bool]:
        # The guest never exits on its own within the test horizon.
        await asyncio.sleep(300)
        return (0, True)


class TestAcpStream:
    def test_acp_stream_is_byte_exact_and_separates_stderr(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _acp, sandbox = acp_sdk(
            monkeypatch,
            [("stdout", b'{"jsonrpc":"2.0"}\n'), ("stderr", b"noise\n")],
        )
        out = io.BytesIO()
        err = io.BytesIO()

        code = run_async(
            gateway.acp_stream(
                "a", ["agent", "--acp"], stdin=io.BytesIO(b""), stdout=out, stderr=err
            )
        )

        assert code == 0
        assert out.getvalue() == b'{"jsonrpc":"2.0"}\n'
        assert err.getvalue() == b"noise\n"
        # The stream opens with a piped stdin.
        ((_, kwargs),) = [(a, k) for a, k in sandbox.exec_calls]
        assert kwargs["stdin"] == microsandbox.Stdin.pipe()

    def test_acp_stream_forwards_host_stdin_to_the_guest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, acp_handle, _sandbox = acp_sdk(monkeypatch, [])
        payload = b'{"id":1}\n' * 3

        code = run_async(
            gateway.acp_stream(
                "a",
                ["agent", "--acp"],
                stdin=io.BytesIO(payload),
                stdout=io.BytesIO(),
                stderr=io.BytesIO(),
            )
        )

        assert code == 0
        assert acp_handle.sink.written == [payload]
        assert acp_handle.sink.closed

    def test_acp_stream_reports_the_guest_exit_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _acp, _sandbox = acp_sdk(
            monkeypatch, [("stdout", b"x\n")], wait_result=(3, False)
        )

        code = run_async(
            gateway.acp_stream(
                "a",
                ["agent"],
                stdin=io.BytesIO(b""),
                stdout=io.BytesIO(),
                stderr=io.BytesIO(),
            )
        )

        assert code == 3

    def test_acp_stream_takes_the_exit_code_from_the_exited_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The exit code comes from the stream's ``exited`` event.

        The handle has one event channel: wait() consumes the events
        the iterator has not read yet. A wait() that runs while the
        output pump iterates steals every remaining event, so the
        session lost all output; the code must come from the pump's
        last event instead. The fake's wait() reports a different code,
        so a session that trusts it fails the test.
        """
        gateway, _acp, _sandbox = acp_sdk(
            monkeypatch,
            [("stdout", b"out\n"), ("exited", b"", 7)],
            wait_result=(99, True),
        )

        code = run_async(
            gateway.acp_stream(
                "a",
                ["agent"],
                stdin=io.BytesIO(b""),
                stdout=io.BytesIO(),
                stderr=io.BytesIO(),
            )
        )

        assert code == 7

    def test_acp_stream_output_survives_a_pending_wait(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The output pump, not wait(), drains the event channel.

        Regression guard for the shared event channel: a wait() started
        next to the iteration consumes the queued events, and the
        byte-exact output would arrive empty. With the fake's shared
        channel, the old concurrent wait() loses both events.
        """
        gateway, _acp, _sandbox = acp_sdk(
            monkeypatch, [("stdout", b"line\n"), ("exited", b"", 0)]
        )
        out = io.BytesIO()

        code = run_async(
            gateway.acp_stream(
                "a", ["agent"], stdin=io.BytesIO(b""), stdout=out, stderr=io.BytesIO()
            )
        )

        assert code == 0
        assert out.getvalue() == b"line\n"

    def test_acp_stream_kills_the_guest_after_the_grace_period(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A guest that stays alive past the grace period is killed.

        stdin reaches EOF at once, the guest emits nothing and never
        exits: the session kills it after the grace period and reports
        0, without sitting out a long timeout.
        """
        sdk = make_fake_sdk()
        acp_handle = HungGuestHandle()

        class Handle2(FakeSandboxHandle):
            async def exec_stream(self, cmd, args=None, **kwargs):
                self.calls.append(("exec_stream", (cmd, args)))
                self.exec_calls.append(((cmd, args), kwargs))
                return acp_handle

        handle = Handle2(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        loop = asyncio.new_event_loop()
        started = time.monotonic()
        try:
            code = loop.run_until_complete(
                gateway.acp_stream(
                    "a",
                    ["agent"],
                    grace_seconds=0.05,
                    stdin=io.BytesIO(b""),
                    stdout=io.BytesIO(),
                    stderr=io.BytesIO(),
                )
            )
        finally:
            loop.close()
        elapsed = time.monotonic() - started

        assert code == 0
        assert acp_handle.killed
        assert elapsed < 5.0, f"session took {elapsed:.1f}s of a 0.05 s grace"

    def test_acp_stream_calls_the_observer_per_direction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _acp, _sandbox = acp_sdk(
            monkeypatch, [("stdout", b"OUT"), ("stderr", b"ERR")]
        )
        seen: list[tuple[str, bytes]] = []

        run_async(
            gateway.acp_stream(
                "a",
                ["agent"],
                stdin=io.BytesIO(b"IN"),
                stdout=io.BytesIO(),
                stderr=io.BytesIO(),
                observer=lambda d, c: seen.append((d, c)),
            )
        )

        assert ("client-to-agent", b"IN") in seen
        assert ("agent-to-client", b"OUT") in seen
        assert ("agent-stderr", b"ERR") in seen

    def test_acp_stream_discards_stderr_without_a_sink(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _acp, _sandbox = acp_sdk(monkeypatch, [("stderr", b"noise\n")])

        code = run_async(
            gateway.acp_stream(
                "a", ["agent"], stdin=io.BytesIO(b""), stdout=io.BytesIO()
            )
        )

        assert code == 0

    def test_acp_stream_returns_zero_when_the_host_stdout_breaks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class BrokenOut:
            def write(self, data: bytes) -> None:
                raise OSError("broken pipe")

            def flush(self) -> None:
                pass

        gateway, acp_handle, _sandbox = acp_sdk(
            monkeypatch, [("stdout", b"x\n")], wait_result=(5, True)
        )

        code = run_async(
            gateway.acp_stream(
                "a", ["agent"], stdin=io.BytesIO(b""), stdout=BrokenOut()
            )
        )

        assert code == 0
        assert acp_handle.killed

    def test_acp_stream_maps_sdk_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(
            sandbox_info("a", "running"), stream_handles=[FakeError("no stream")]
        )
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb exec --stream failed"):
            run_async(
                gateway.acp_stream(
                    "a", ["agent"], stdin=io.BytesIO(b""), stdout=io.BytesIO()
                )
            )

    def test_acp_stream_rejects_an_empty_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(ValueError, match="empty"):
            run_async(
                gateway.acp_stream("a", [], stdin=io.BytesIO(b""), stdout=io.BytesIO())
            )

    def test_acp_stream_delivers_the_reply_after_stdin_eof(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A guest reply written after host stdin EOF still arrives.

        The binary pump keeps copying stdout and stderr during the
        grace period after EOF; the gateway pump must do the same,
        instead of cancelling the output pump as soon as stdin ends.
        """
        sdk = make_fake_sdk()
        acp_handle = EofReplyHandle()

        class Handle2(FakeSandboxHandle):
            async def exec_stream(self, cmd, args=None, **kwargs):
                self.calls.append(("exec_stream", (cmd, args)))
                self.exec_calls.append(((cmd, args), kwargs))
                return acp_handle

        handle = Handle2(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)
        out = io.BytesIO()

        code = run_async(
            gateway.acp_stream(
                "a",
                ["agent"],
                stdin=io.BytesIO(b"request\n"),
                stdout=out,
                stderr=io.BytesIO(),
            )
        )

        assert code == 4
        assert out.getvalue() == b"late reply\n"
        assert acp_handle.sink.closed
        assert not acp_handle.killed

    def test_acp_stream_kills_the_guest_when_stdout_breaks_after_eof(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stdout break during the grace loop stops the guest at once.

        stdin hits EOF, the guest keeps running, and the host stdout
        write fails when the next output event arrives. The session must
        kill the guest (the binary pump does), return 0, and leave no
        pending task behind for the loop close to destroy.
        """
        sdk = make_fake_sdk()
        acp_handle = SlowStdoutHandle()

        class Handle2(FakeSandboxHandle):
            async def exec_stream(self, cmd, args=None, **kwargs):
                self.calls.append(("exec_stream", (cmd, args)))
                self.exec_calls.append(((cmd, args), kwargs))
                return acp_handle

        handle = Handle2(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        code = run_async(
            gateway.acp_stream(
                "a",
                ["agent"],
                grace_seconds=10.0,
                stdin=io.BytesIO(b"request\n"),
                stdout=BrokenStdout(),
                stderr=io.BytesIO(),
            )
        )

        assert code == 0
        assert acp_handle.killed

    def test_acp_stream_kills_quickly_when_stdout_breaks_after_eof(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The kill must not wait for the full grace period.

        Same scenario with a long grace period: the host_gone event
        wakes the grace loop, so the session ends well below the grace
        period instead of stretching to it.
        """
        sdk = make_fake_sdk()
        acp_handle = SlowStdoutHandle()

        class Handle2(FakeSandboxHandle):
            async def exec_stream(self, cmd, args=None, **kwargs):
                self.calls.append(("exec_stream", (cmd, args)))
                self.exec_calls.append(((cmd, args), kwargs))
                return acp_handle

        handle = Handle2(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        loop = asyncio.new_event_loop()
        started = time.monotonic()
        try:
            loop.run_until_complete(
                gateway.acp_stream(
                    "a",
                    ["agent"],
                    grace_seconds=60.0,
                    stdin=io.BytesIO(b"request\n"),
                    stdout=BrokenStdout(),
                    stderr=io.BytesIO(),
                )
            )
        finally:
            loop.close()
        elapsed = time.monotonic() - started

        assert acp_handle.killed
        # Without the wake-on-host-gone, the session would sit out the
        # full 60 s grace period.
        assert elapsed < 30.0, f"session took {elapsed:.1f}s of a 60 s grace"


class TestExecPiped:
    def test_exec_piped_forwards_stdin_and_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The piped exec forwards host stdin and writes the output out."""
        gateway, piped_handle, sandbox = acp_sdk(
            monkeypatch,
            [("stdout", b"hi\n"), ("stderr", b"noise\n"), ("exited", b"", 5)],
        )
        out = io.BytesIO()
        err = io.BytesIO()

        code = run_async(
            gateway.exec_piped(
                "a", ["cat"], stdin=io.BytesIO(b"IN\n"), stdout=out, stderr=err
            )
        )

        assert code == 5
        assert piped_handle.sink.written == [b"IN\n"]
        assert piped_handle.sink.closed
        assert out.getvalue() == b"hi\n"
        assert err.getvalue() == b"noise\n"
        # The stream opens with a piped stdin and without a TTY.
        ((_, kwargs),) = [(a, k) for a, k in sandbox.exec_calls]
        assert kwargs["stdin"] == microsandbox.Stdin.pipe()
        assert not kwargs.get("tty")
        assert not piped_handle.killed

    def test_exec_piped_delivers_output_after_stdin_eof(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Output the guest writes after stdin EOF still arrives.

        The sink closes at EOF, but the output pump keeps running and
        there is no grace kill: a command that keeps working with its
        stdin at ``</dev/null`` runs to its end.
        """
        sdk = make_fake_sdk()
        piped_handle = LateOutputHandle()

        class Handle2(FakeSandboxHandle):
            async def exec_stream(self, cmd, args=None, **kwargs):
                self.calls.append(("exec_stream", (cmd, args)))
                self.exec_calls.append(((cmd, args), kwargs))
                return piped_handle

        handle = Handle2(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)
        out = io.BytesIO()

        code = run_async(
            gateway.exec_piped(
                "a",
                ["sh", "-c", "sleep 8; echo done"],
                stdin=io.BytesIO(b""),
                stdout=out,
                stderr=io.BytesIO(),
            )
        )

        assert code == 0
        assert out.getvalue() == b"done\n"
        assert piped_handle.sink.closed
        assert not piped_handle.killed

    def test_exec_piped_kills_the_guest_when_stdout_breaks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A broken host stdout stops the session and kills the guest."""
        gateway, piped_handle, _sandbox = acp_sdk(
            monkeypatch, [("stdout", b"x\n"), ("exited", b"", 0)]
        )

        code = run_async(
            gateway.exec_piped(
                "a",
                ["cat"],
                stdin=io.BytesIO(b""),
                stdout=BrokenStdout(),
                stderr=io.BytesIO(),
            )
        )

        assert code == 0
        assert piped_handle.killed

    def test_exec_piped_rejects_an_empty_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(ValueError, match="empty"):
            run_async(gateway.exec_piped("a", []))

    def test_piped_stream_exit_code_survives_stdin_left_open(
        self, tmp_path: Path
    ) -> None:
        """The guest exit code survives a host stdin that never EOFs.

        Regression test, run in a subprocess: the stdin pump thread
        blocks on the host stdin, the guest exits first, and the
        interpreter shuts down with the thread still parked in the
        read. A read1 on the buffered ``sys.stdin.buffer`` holds the
        buffer lock there, and CPython aborts with
        ``_enter_buffered_busy`` (exit 134, seen as SIGABRT on the host
        S1 check) instead of returning the exit code. The fd read
        (``os.read``) does not hold the lock, so the exit code arrives.
        The helper is shared, so this covers acp_stream and exec_piped.
        """
        child_code = """
import asyncio
import io
import sys
from types import SimpleNamespace

from agent_circus.msb_sdk import _forward_piped_stream


class Sink:
    async def write(self, data):
        pass

    async def close(self):
        pass


class Handle:
    def __init__(self):
        self.sink = Sink()

    def take_stdin(self):
        return self.sink

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        # The guest ends the stream at once, while the host stdin is
        # still open and the stdin pump thread is parked in a read.
        yield SimpleNamespace(event_type="exited", data=b"", code=7)

    async def wait(self):
        return (7, True)


code = asyncio.run(
    _forward_piped_stream(
        Handle(),
        operation="exec",
        stdin=sys.stdin.buffer,
        stdout=io.BytesIO(),
        stderr=io.BytesIO(),
    )
)
sys.exit(int(code))
"""
        # The write end stays open in this process for the whole child
        # run, so the child's stdin never reaches EOF.
        read_fd, write_fd = os.pipe()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=read_fd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        finally:
            os.close(read_fd)
        try:
            assert proc.stderr is not None  # a PIPE, set above
            stderr_text = proc.stderr.read().decode(errors="replace")
            returncode = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
            pytest.fail("the child hung instead of exiting with code 7")
        finally:
            os.close(write_fd)
        assert returncode == 7, (
            f"exit code was {returncode} (134 = the shutdown abort), "
            f"stderr:\n{stderr_text}"
        )


class LateOutputHandle:
    """A fake SDK handle whose guest writes output after stdin EOF.

    The stdout event and the exit code come only after the stdin sink
    closed and a short delay, so the test covers a command that keeps
    working with stdin at EOF (no grace kill may cut it short).

    :param reply: The stdout bytes the guest writes late.
    :param delay: Seconds between the sink close and the output.
    """

    def __init__(self, reply: bytes = b"done\n", delay: float = 0.05) -> None:
        self.sink = FakeExecSink()
        self.reply = reply
        self.delay = delay
        self.killed = False
        self._events = [
            SimpleNamespace(event_type="stdout", data=self.reply, code=None),
            SimpleNamespace(event_type="exited", data=b"", code=0),
        ]
        self._next_event_index = 0

    def take_stdin(self) -> FakeExecSink:
        return self.sink

    async def kill(self) -> None:
        self.killed = True

    def _take_event(self) -> Any:
        """Pop the next queued event, or ``None`` when the channel is empty."""
        if self._next_event_index < len(self._events):
            event = self._events[self._next_event_index]
            self._next_event_index += 1
            return event
        return None

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        # The guest starts producing only after its stdin ended.
        while not self.sink.closed:
            await asyncio.sleep(0.005)
        await asyncio.sleep(self.delay)
        while (event := self._take_event()) is not None:
            yield event

    async def wait(self) -> tuple[int, bool]:
        # One shared channel: drain the events the iteration has not
        # read yet, then report the exit code.
        while self._take_event() is not None:
            pass
        return (0, True)


class TestVolumesAndImages:
    def test_volumes_convert_to_agent_circus_volume_info(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        sdk.volumes = [
            {
                "name": "agents-x-docker",
                "kind": FakeEnum("disk"),
                "capacity_bytes": 100,
            },
            {"name": "default", "kind": FakeEnum("dir"), "capacity_bytes": None},
        ]
        gateway = make_gateway(monkeypatch, sdk)

        volumes = run_async(gateway.list_volumes())

        assert volumes == [
            VolumeInfo(name="agents-x-docker", kind="disk", capacity_bytes=100),
            VolumeInfo(name="default", kind="dir", capacity_bytes=None),
        ]

    def test_images_convert_to_agent_circus_image_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        class FakeImageHandle:
            def __init__(self, reference: str, size_bytes: int | None) -> None:
                self.reference = reference
                self.size_bytes = size_bytes

        sdk.images = [
            FakeImageHandle("ghcr.io/example/base:1", 299823103),
            FakeImageHandle("alpine", None),
        ]
        gateway = make_gateway(monkeypatch, sdk)

        images = run_async(gateway.list_images())

        assert images == [
            ImageEntry(reference="ghcr.io/example/base:1", size_bytes=299823103),
            ImageEntry(reference="alpine", size_bytes=None),
        ]

    def test_image_exists_reports_cache_membership(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def inspect_static(reference: str) -> None:
            if reference == "missing":
                raise ImageNotFoundError("image not found")

        sdk.Image.__dict__["inspect"] = inspect_static
        gateway = make_gateway(monkeypatch, sdk)

        assert run_async(gateway.image_exists("present")) is True
        assert run_async(gateway.image_exists("missing")) is False

    def test_image_exists_maps_other_sdk_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def inspect_static(reference: str) -> None:
            raise FakeError("io error")

        sdk.Image.__dict__["inspect"] = inspect_static
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError) as excinfo:
            run_async(gateway.image_exists("broken"))
        assert "image inspect" in str(excinfo.value)


class TestBoot:
    """The boot mapping: agent-circus settings to SDK create() shapes."""

    def _gateway(self, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
        sdk = make_fake_sdk()

        async def create_static(name: str, **kwargs: Any) -> None:
            sdk.boot_calls.append((name, kwargs))

        sdk.Sandbox.__dict__["create"] = create_static
        gateway = make_gateway(monkeypatch, sdk)
        return gateway, sdk

    def test_boot_maps_the_basic_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                memory_mib=4096,
                cpus=2,
                env={"FOO": "bar"},
                workdir="/workspace",
                init="/init",
            )
        )

        ((name, kwargs),) = sdk.boot_calls
        assert name == "agents-demo"
        assert kwargs["image"]._to_image_str() == "localhost/ac:1"
        assert kwargs["memory"] == 4096
        assert kwargs["cpus"] == 2
        assert kwargs["env"] == {"FOO": "bar"}
        assert kwargs["workdir"] == "/workspace"
        assert kwargs["init"] == "/init"
        assert kwargs["detached"] is True
        assert kwargs["volumes"] is None
        assert kwargs["network"] is None
        assert kwargs["ports"] is None
        assert kwargs["patches"] is None

    def test_boot_maps_directory_and_file_binds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                mounts=[
                    ("/home/u/project", "/workspace", False),
                    ("/home/u/.env", "/workspace/.env", True),
                ],
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        volumes = kwargs["volumes"]
        assert set(volumes) == {"/workspace", "/workspace/.env"}
        assert volumes["/workspace"]._to_dict()["bind"] == "/home/u/project"
        assert volumes["/workspace"]._to_dict()["readonly"] is False
        # A shadow mask is a single-file read-only bind (spike G3).
        assert volumes["/workspace/.env"]._to_dict()["bind"] == "/home/u/.env"
        assert volumes["/workspace/.env"]._to_dict()["readonly"] is True

    def test_boot_maps_docker_disk_and_persistent_volume(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                docker_disk_mib=10240,
                docker_volume="agents-demo-docker",
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        volumes = kwargs["volumes"]
        assert set(volumes) == {DOCKER_DATA_GUEST_PATH}
        spec = volumes[DOCKER_DATA_GUEST_PATH]._to_dict()
        assert spec["named"] == "agents-demo-docker"
        assert spec["named_kind"] == "disk"
        assert spec["size_mib"] == 10240
        # The mode must ensure the volume exists (the binary
        # --mount-named creates it too); without it the first up fails
        # with "volume not found".
        assert spec["named_mode"] == "ensure-exists"

    def test_boot_maps_an_owned_docker_disk(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                docker_disk_mib=10240,
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        spec = kwargs["volumes"][DOCKER_DATA_GUEST_PATH]._to_dict()
        assert spec["owned"] == "disk"
        assert spec["size_mib"] == 10240

    def test_boot_maps_data_volumes_as_named_disks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                mounts=[("/home/u/project", "/workspace", False)],
                data_volumes=[
                    ("agents-demo.data.hermes-home", "/var/lib/hermes", 10240),
                    ("agents-demo.data.cache", "/var/cache/app", 2048),
                ],
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        volumes = kwargs["volumes"]
        assert set(volumes) == {
            "/workspace",
            "/var/lib/hermes",
            "/var/cache/app",
        }
        home = volumes["/var/lib/hermes"]._to_dict()
        assert home["named"] == "agents-demo.data.hermes-home"
        assert home["named_kind"] == "disk"
        assert home["size_mib"] == 10240
        assert home["named_mode"] == "ensure-exists"
        cache = volumes["/var/cache/app"]._to_dict()
        assert cache["named"] == "agents-demo.data.cache"
        assert cache["named_kind"] == "disk"
        assert cache["size_mib"] == 2048
        assert cache["named_mode"] == "ensure-exists"

    def test_boot_rejects_data_volume_at_existing_mount(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        with pytest.raises(ConfigurationError, match="already mounted"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    mounts=[("/home/u/project", "/data", False)],
                    data_volumes=[("agents-demo.data.x", "/data", 1024)],
                )
            )
        assert sdk.boot_calls == []

    def test_boot_rejects_a_docker_volume_without_a_size(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _sdk = self._gateway(monkeypatch)

        with pytest.raises(ConfigurationError, match="needs a docker disk size"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    docker_volume="agents-demo-docker",
                )
            )

    def test_boot_maps_network_profiles(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                network_mode="public,private",
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        policy = kwargs["network"]._to_dict()["custom_policy"]
        destinations = {
            rule["destination"]
            for rule in policy["rules"]
            if rule.get("destination_kind") == "group"
        }
        assert {"public", "private"}.issubset(destinations)

    def test_boot_rejects_an_unknown_network_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _sdk = self._gateway(monkeypatch)

        with pytest.raises(ConfigurationError, match="Unknown network profile"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    network_mode="public,bogus",
                )
            )

    def test_boot_maps_tcp_and_udp_ports(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                ports=[
                    ("127.0.0.1", 7780, 7780, "tcp"),
                    ("0.0.0.0", 5353, 53, "udp"),
                ],
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        bindings = kwargs["ports"]
        assert bindings[0].host_port == 7780
        assert bindings[0].guest_port == 7780
        assert bindings[0].bind == "127.0.0.1"
        assert bindings[1].protocol.value == "udp"

    def test_boot_rejects_an_unknown_port_protocol(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _sdk = self._gateway(monkeypatch)

        with pytest.raises(ConfigurationError, match="Unknown port protocol"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    ports=[("127.0.0.1", 1, 1, "sctp")],
                )
            )

    def test_boot_maps_the_root_disk_kinds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        for kind in ("managed", "flat", "tmpfs"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    root_disk_kind=kind,
                    root_disk_size_mib=16384,
                )
            )

        root_disks = [kwargs["image"]._root_disk for _name, kwargs in sdk.boot_calls]
        assert [d.kind.value for d in root_disks] == ["managed", "flat", "tmpfs"]
        assert all(d.size_mib == 16384 for d in root_disks)

    def test_boot_rejects_an_unknown_root_disk_kind(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _sdk = self._gateway(monkeypatch)

        with pytest.raises(ConfigurationError, match="Unknown root disk kind"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    root_disk_kind="bogus",
                    root_disk_size_mib=16384,
                )
            )

    def test_boot_rejects_a_root_disk_kind_without_a_size(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, _sdk = self._gateway(monkeypatch)

        with pytest.raises(ConfigurationError, match="needs a size"):
            run_async(
                gateway.boot(
                    "agents-demo",
                    image="localhost/ac:1",
                    root_disk_kind="managed",
                )
            )

    def test_boot_builds_the_trust_host_cas_patch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        bundle = tmp_path / "ca-bundle.crt"
        bundle.write_bytes(b"-----BEGIN CERTIFICATE-----\nhost\n")
        gateway = make_gateway(monkeypatch, make_fake_sdk())
        sdk = msb_sdk._sdk()

        async def create_static(name: str, **kwargs: Any) -> None:
            sdk.boot_calls.append((name, kwargs))

        sdk.Sandbox.__dict__["create"] = create_static
        monkeypatch.setenv("SSL_CERT_FILE", str(bundle))

        run_async(
            gateway.boot("agents-demo", image="localhost/ac:1", trust_host_cas=True)
        )

        ((_name, kwargs),) = sdk.boot_calls
        (patch,) = kwargs["patches"]
        assert patch._to_dict()["path"] == msb_sdk.GUEST_CA_BUNDLE
        # The binary --trust-host-cas appends (M8: the guest ends with
        # the image CAs plus the host CAs), so the patch appends too.
        assert patch._to_dict()["kind"] == "append"
        assert "host" in patch._to_dict()["content"]
        # The boot records the setting as a label, so the drift check
        # can read it from the saved config.
        assert kwargs["labels"] == {msb_sdk.TRUST_HOST_CAS_LABEL: "true"}

    def test_boot_records_the_label_when_the_setting_is_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot("agents-demo", image="localhost/ac:1", trust_host_cas=False)
        )

        ((_name, kwargs),) = sdk.boot_calls
        assert kwargs["labels"] == {msb_sdk.TRUST_HOST_CAS_LABEL: "false"}

    def test_boot_fails_loudly_without_a_host_ca_bundle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway = make_gateway(monkeypatch, make_fake_sdk())
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.setattr(msb_sdk, "CA_BUNDLE_CANDIDATES", ("/nonexistent/bundle",))

        with pytest.raises(ConfigurationError, match="host CA bundle"):
            run_async(
                gateway.boot("agents-demo", image="localhost/ac:1", trust_host_cas=True)
            )

    def test_boot_maps_the_vsock_routes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gateway, sdk = self._gateway(monkeypatch)

        run_async(
            gateway.boot(
                "agents-demo",
                image="localhost/ac:1",
                vsock={"/run/host/ssh-agent.sock": 22022},
            )
        )

        ((_name, kwargs),) = sdk.boot_calls
        assert kwargs["vsock"] == {"/run/host/ssh-agent.sock": 22022}

    def test_boot_maps_sdk_errors_with_the_run_operation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def failing_create(name: str, **kwargs: Any) -> None:
            raise FakeError("boot refused")

        sdk.Sandbox.__dict__["create"] = failing_create
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="msb run --detach failed"):
            run_async(gateway.boot("agents-demo", image="localhost/ac:1"))


class TestHostCaBundle:
    """The host CA bundle lookup order for the trust_host_cas patch."""

    def test_ssl_cert_file_wins_over_the_known_paths(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom = tmp_path / "custom-bundle.crt"
        custom.write_bytes(b"custom")
        monkeypatch.setenv("SSL_CERT_FILE", str(custom))

        assert msb_sdk._host_ca_bundle() == custom

    def test_falls_through_from_an_unreadable_ssl_cert_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        debian = tmp_path / "debian-bundle.crt"
        debian.write_bytes(b"debian")
        monkeypatch.setattr(
            msb_sdk, "CA_BUNDLE_CANDIDATES", (str(debian), "/nonexistent/bundle")
        )

        assert (
            msb_sdk._host_ca_bundle({"SSL_CERT_FILE": "/nonexistent/ssl-cert-file"})
            == debian
        )

    def test_first_readable_candidate_wins(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        first = tmp_path / "first.crt"
        first.write_bytes(b"first")
        second = tmp_path / "second.crt"
        second.write_bytes(b"second")
        monkeypatch.setattr(
            msb_sdk,
            "CA_BUNDLE_CANDIDATES",
            ("/nonexistent/bundle", str(first), str(second)),
        )

        assert msb_sdk._host_ca_bundle({}) == first

    def test_fails_when_no_candidate_is_readable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            msb_sdk, "CA_BUNDLE_CANDIDATES", ("/nonexistent/a", "/nonexistent/b")
        )

        with pytest.raises(ConfigurationError, match="SSL_CERT_FILE"):
            msb_sdk._host_ca_bundle({})

    def test_an_empty_ssl_cert_file_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        candidate = tmp_path / "bundle.crt"
        candidate.write_bytes(b"bundle")
        monkeypatch.setattr(msb_sdk, "CA_BUNDLE_CANDIDATES", (str(candidate),))

        # An empty value must not be treated as a path.
        assert msb_sdk._host_ca_bundle({"SSL_CERT_FILE": ""}) == candidate


class TestCreateGateway:
    def test_create_gateway_resolves_the_configured_binary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolved: list[str | None] = []
        pinned: list[str] = []

        def fake_resolve(config_binary: str | None) -> Path:
            resolved.append(config_binary)
            return Path("/resolved/msb")

        monkeypatch.setattr(msb_sdk, "resolve_msb_binary", fake_resolve, raising=True)
        monkeypatch.setattr(msb_sdk, "set_runtime_msb_path", pinned.append)
        monkeypatch.setattr(msb_sdk, "microsandbox", make_fake_sdk(), raising=True)

        gateway = create_gateway("/custom/msb")

        assert isinstance(gateway, MsbSdkGateway)
        assert resolved == ["/custom/msb"]
        assert pinned == ["/resolved/msb"]
