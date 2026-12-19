"""Tests for the msb SDK gateway skeleton (Phase 1)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from microsandbox_core.errors import MicrosandboxError

from agent_circus import msb_sdk
from agent_circus.exceptions import ConfigurationError, MsbCommandError
from agent_circus.images import ImageEntry
from agent_circus.msb_sdk import (
    BACKEND_ENV_VAR,
    MsbSdkGateway,
    resolve_backend,
    run_async,
)
from agent_circus.sandbox import SandboxInfo, VolumeInfo


class FakeEnum:
    """A fake SDK StrEnum member with a ``value`` attribute."""

    def __init__(self, value: str) -> None:
        self.value = value


class FakeNamespace:
    """Attribute bag standing in for one SDK class surface."""

    def __init__(self, **attrs: Any) -> None:
        self.__dict__.update(attrs)


class FakeSandboxHandle:
    """A fake SDK ``Sandbox`` handle: info(), stop(), kill()."""

    def __init__(self, info: dict[str, Any], *, stop_fails: bool = False) -> None:
        self.info_result = info
        self.stop_fails = stop_fails
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def info(self) -> dict[str, Any]:
        self.calls.append(("info", ()))
        return self.info_result

    async def stop(self, timeout: float | None = None) -> None:
        self.calls.append(("stop", (timeout,)))
        if self.stop_fails:
            raise FakeError("stop failed")

    async def kill(self) -> None:
        self.calls.append(("kill", ()))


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
    """A fake SDK ``SandboxPage``."""

    def __init__(
        self, sandboxes: list[FakeSandboxHandle], next_cursor: str | None = None
    ) -> None:
        self.sandboxes = sandboxes
        self.next_cursor = next_cursor


class FakeError(MicrosandboxError):
    """Raised by fakes where the SDK would fail."""


class FakeSdkModule:
    """A fake ``microsandbox`` module recording the gateway's calls."""

    def __init__(self) -> None:
        self.pages: list[FakePage] = []
        self.sandboxes: dict[str, FakeSandboxHandle] = {}
        self.volumes: list[dict[str, Any]] = []
        self.images: list[Any] = []
        self.list_with_cursor: str | None = None
        self.start_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.remove_calls: list[str] = []
        #: Class surfaces; make_gateway() fills them.
        self.Sandbox = FakeNamespace()
        self.Volume = FakeNamespace()
        self.Image = FakeNamespace()

    def _page_for(self, cursor: str | None) -> FakePage:
        if cursor is None:
            return self.pages[0]
        return self.pages[1]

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

        self.Volume.__dict__.update(list=volume_list_static)

        async def image_list_static() -> list[Any]:
            return self.images

        self.Image.__dict__.update(list=image_list_static)


def make_fake_sdk(*, pages: list[FakePage] | None = None) -> FakeSdkModule:
    """Build a fake SDK module with its fake operations bound."""
    sdk = FakeSdkModule()
    sdk.pages = pages or []
    sdk.install()
    return sdk


def make_gateway(monkeypatch: pytest.MonkeyPatch, sdk: FakeSdkModule) -> MsbSdkGateway:
    """Build a gateway bound to *sdk*, with a fake binary pin."""
    monkeypatch.setattr(msb_sdk, "microsandbox", sdk, raising=True)
    recorded: list[str] = []
    monkeypatch.setattr(msb_sdk, "set_runtime_msb_path", recorded.append, raising=True)
    gateway = MsbSdkGateway(Path("/fake/msb"))
    assert recorded == ["/fake/msb"]
    return gateway


class TestResolveBackend:
    def test_resolve_backend_defaults_to_cli(self) -> None:
        assert resolve_backend({}) == "cli"

    def test_resolve_backend_reads_sdk_value(self) -> None:
        assert resolve_backend({BACKEND_ENV_VAR: "sdk"}) == "sdk"

    def test_resolve_backend_reads_cli_value(self) -> None:
        assert resolve_backend({BACKEND_ENV_VAR: "cli"}) == "cli"

    def test_resolve_backend_rejects_unknown_value(self) -> None:
        with pytest.raises(ConfigurationError) as excinfo:
            resolve_backend({BACKEND_ENV_VAR: "both"})
        assert "both" in str(excinfo.value)
        assert BACKEND_ENV_VAR in str(excinfo.value)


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
            [FakeSandboxHandle(sandbox_info("b", "stopped"))], next_cursor=None
        )
        sdk = make_fake_sdk(pages=[page1, page2])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes())

        assert sdk.list_with_cursor == "c2"
        assert [e.name for e in entries] == ["a", "b"]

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
            )
        ]

    def test_list_running_only_drops_stopped_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        page = FakePage(
            [
                FakeSandboxHandle(sandbox_info("a", "running")),
                FakeSandboxHandle(sandbox_info("b", "stopped")),
            ]
        )
        sdk = make_fake_sdk(pages=[page])
        gateway = make_gateway(monkeypatch, sdk)

        entries = run_async(gateway.list_sandboxes(running_only=True))

        assert [e.name for e in entries] == ["a"]

    def test_list_maps_sdk_errors_to_msb_command_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()

        async def failing_list() -> FakePage:
            raise FakeError("runtime unreachable")

        sdk.Sandbox.__dict__["list"] = failing_list
        gateway = make_gateway(monkeypatch, sdk)

        with pytest.raises(MsbCommandError, match="runtime unreachable"):
            run_async(gateway.list_sandboxes())


class TestLifecycle:
    def test_start_passes_detached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sdk = make_fake_sdk()
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.start("a"))

        assert sdk.start_calls == [(("a",), {"detached": True})]

    def test_stop_graceful_calls_stop_with_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sdk = make_fake_sdk()
        handle = FakeSandboxHandle(sandbox_info("a", "running"))
        sdk.sandboxes["a"] = handle
        gateway = make_gateway(monkeypatch, sdk)

        run_async(gateway.stop("a", timeout=45.0))

        assert [("stop", (45.0,))] == [c for c in handle.calls if c[0] == "stop"]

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
