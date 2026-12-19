"""Tests for the msb SDK gateway skeleton (Phase 1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from microsandbox_core.errors import MicrosandboxError, SandboxNotFoundError

from agent_circus import msb_sdk
from agent_circus.exceptions import ConfigurationError, MsbCommandError
from agent_circus.images import ImageEntry
from agent_circus.msb_sdk import (
    BACKEND_ENV_VAR,
    MsbSdkGateway,
    create_gateway,
    resolve_backend,
    run_async,
)
from agent_circus.projects import project_root_mount_sources
from agent_circus.sandbox import (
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
    ) -> None:
        self.info_result = info
        self.config_result = config if config is not None else {"spec": {"image": None}}
        self.stop_fails = stop_fails
        self.kill_fails = kill_fails
        self.info_error = info_error
        self.config_error = config_error
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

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
    """A fake ``microsandbox`` module recording the gateway's calls."""

    def __init__(self) -> None:
        self.pages: list[FakePage] = []
        self.sandboxes: dict[str, FakeSandboxHandle] = {}
        self.volumes: list[dict[str, Any]] = []
        self.images: list[Any] = []
        self.list_with_cursor: str | None = None
        self.start_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.remove_calls: list[str] = []
        #: Bulk metrics result: name -> native-shaped sample object.
        self.metrics_bulk: dict[str, Any] = {}
        self.metrics_error: Exception | None = None
        #: Class surfaces; make_gateway() fills them.
        self.Sandbox = FakeNamespace()
        self.Volume = FakeNamespace()
        self.Image = FakeNamespace()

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

        self.Volume.__dict__.update(list=volume_list_static)

        async def image_list_static() -> list[Any]:
            return self.images

        self.Image.__dict__.update(list=image_list_static)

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
