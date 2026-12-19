"""Tests for the AGENT_CIRCUS_MSB_BACKEND switch on the read-only commands.

The sdk backend must serve the same output as the cli backend through
the gateway; the cli backend must keep working unchanged. The gateway
is the shared :class:`tests.fake_gateway.FakeGateway`, whose shapes
follow the host output in ``tasks/msb-sdk-spike/RESULTS.md``.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fake_gateway import FakeGateway, sandbox_entry, saved_config_spec
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.config import sandbox_name_for_workspace
from agent_circus.images import ImageEntry
from agent_circus.msb_sdk import MsbSdkGateway
from agent_circus.sandbox import SandboxMetrics

runner = CliRunner()


def _patched_gateway(monkeypatch: pytest.MonkeyPatch) -> FakeGateway:
    """Patch create_gateway and return the fake gateway it serves."""
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    return gateway


def test_ps_sdk_backend_reports_the_workspace_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_CIRCUS_MSB_BACKEND", "sdk")
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.8.5")
    gateway = _patched_gateway(monkeypatch)
    name = sandbox_name_for_workspace(tmp_path)
    gateway.sandboxes = [
        sandbox_entry("agents-other-project"),
        sandbox_entry(name),
    ]
    gateway.saved_config_results[name] = saved_config_spec(
        workspace=str(tmp_path),
        ports=[("127.0.0.1", 7777, 7777, "tcp")],
    )

    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert result.output.startswith("PROJECT")
    assert name.removeprefix("agents-") in result.output
    assert "Running" in result.output
    assert "agents-other-project" not in result.output


def test_ps_sdk_backend_reports_a_workspace_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_CIRCUS_MSB_BACKEND", "sdk")
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.8.5")
    gateway = _patched_gateway(monkeypatch)
    name = sandbox_name_for_workspace(tmp_path)
    gateway.sandboxes = [sandbox_entry(name)]
    gateway.saved_config_results[name] = saved_config_spec(
        workspace="/elsewhere/learning"
    )

    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "belongs to workspace" in result.output


def test_ps_cli_backend_keeps_the_invoker_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the switch, the gateway must not be built."""
    monkeypatch.setenv("AGENT_CIRCUS_MSB_BACKEND", "cli")
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.8.5")

    def fail(binary: object) -> MsbSdkGateway:
        raise AssertionError("create_gateway must not run on the cli backend")

    monkeypatch.setattr(cli_module, "create_gateway", fail)
    name = sandbox_name_for_workspace(tmp_path)

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            pass

        def run(self, args: list[str], **kwargs: Any) -> Any:
            if args and args[0] == "inspect":
                stdout = json.dumps(
                    {
                        "config": {
                            "spec": {
                                "mounts": [
                                    {
                                        "type": "Bind",
                                        "host": str(tmp_path),
                                        "guest": "/workspace",
                                    }
                                ]
                            }
                        }
                    }
                )
            else:
                stdout = json.dumps([{"name": name, "status": "Running"}])
            from types import SimpleNamespace

            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)

    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert name.removeprefix("agents-") in result.output


def test_volumes_sdk_backend_lists_through_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_CIRCUS_MSB_BACKEND", "sdk")
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.8.5")
    gateway = _patched_gateway(monkeypatch)
    from agent_circus.sandbox import VolumeInfo

    gateway.volumes = [
        VolumeInfo(name="agents-demo-docker", kind="disk", capacity_bytes=4096)
    ]

    result = runner.invoke(app, ["volumes", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "agents-demo-docker" in result.output


def test_image_prune_dry_run_lists_through_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_CIRCUS_MSB_BACKEND", "sdk")
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.8.5")
    gateway = _patched_gateway(monkeypatch)
    gateway.sandboxes = [sandbox_entry("agents-demo")]
    gateway.images = [
        ImageEntry(reference=f"localhost/agent-circus:{'a' * 12}", size_bytes=2048)
    ]
    (tmp_path / "ws").mkdir()

    result = runner.invoke(
        app, ["image", "prune", "-w", str(tmp_path / "ws"), "--dry-run"]
    )

    assert result.exit_code == 0
    assert f"Would remove image localhost/agent-circus:{'a' * 12}" in result.output


def test_dashboard_refresh_reads_through_the_gateway() -> None:
    """One refresh round lists, inspects, and fetches metrics via the gateway."""
    from agent_circus.dashboard import DashboardCollector
    from agent_circus.sandbox import SandboxMetrics

    gateway = FakeGateway()
    gateway.sandboxes = [sandbox_entry("agents-demo")]
    gateway.saved_config_results["agents-demo"] = saved_config_spec(
        workspace="/home/user/project",
        ports=[("127.0.0.1", 7779, 7777, "tcp"), ("0.0.0.0", 7780, 7780, "tcp")],
    )
    gateway.metrics_result = {
        "agents-demo": SandboxMetrics(
            name="agents-demo",
            state="running",
            cpu_percent=12.5,
            memory_used_bytes=1000,
        )
    }

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            pass

        def run(self, args: list[str], **kwargs: Any) -> Any:
            raise AssertionError("the invoker must not run list/inspect/metrics")

    async def no_router(forward: object) -> None:
        return None

    collector = DashboardCollector(
        FakeInvoker(Path("/fake")),
        8080,
        router_fetch=no_router,
        backend=gateway,
    )

    async def collect() -> Any:
        views, _generated_at, refresh_error, metrics_error = await collector.sandboxes()
        return views, refresh_error, metrics_error

    views, refresh_error, metrics_error = asyncio.run(collect())

    assert refresh_error is None
    assert metrics_error is None
    assert len(views) == 1
    view = views[0]
    assert view["managed"] is True
    assert view["project"] == "demo"
    assert view["ports"] == [
        {"host": "127.0.0.1", "host_port": 7779, "guest_port": 7777, "protocol": "tcp"}
    ]
    assert view["resources"]["cpu_percent"] == pytest.approx(12.5)


def test_router_resolver_reads_through_the_gateway() -> None:
    """The resolver answers from the gateway's saved config."""
    from agent_circus.proxy import RouterResolver

    gateway = FakeGateway()
    gateway.saved_config_results["agents-demo"] = saved_config_spec(
        ports=[("0.0.0.0", 7780, 7780, "tcp")],
    )

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            pass

        def run(self, args: list[str], **kwargs: Any) -> Any:
            raise AssertionError("the invoker must not run inspect")

    resolver = RouterResolver(FakeInvoker(Path("/fake")), backend=gateway)
    lookup = asyncio.run(resolver.resolve("agents-demo"))
    assert lookup.status == "ok"
    assert lookup.address == ("127.0.0.1", 7780)


def test_dashboard_metrics_timeout_on_the_sdk_backend() -> None:
    """A gateway whose metrics never returns hits the collector timeout."""
    from agent_circus.dashboard import METRICS_TIMEOUT_S, DashboardCollector

    gateway = FakeGateway()
    gateway.sandboxes = [sandbox_entry("agents-demo")]
    gateway.saved_config_results["agents-demo"] = saved_config_spec()
    gateway.metrics_result = {}
    gateway.metrics_hang = True

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            pass

        def run(self, args: list[str], **kwargs: Any) -> Any:
            raise AssertionError("the invoker must not run list/inspect/metrics")

    async def no_router(forward: object) -> None:
        return None

    collector = DashboardCollector(
        FakeInvoker(Path("/fake")),
        8080,
        clock=lambda: 1000.0,
        router_fetch=no_router,
        backend=gateway,
    )

    async def collect() -> Any:
        return await collector._collect_metrics()

    started = time.monotonic()
    metrics = asyncio.run(collect())
    elapsed = time.monotonic() - started

    assert metrics == {}
    assert gateway.metrics_timeout_seen == pytest.approx(METRICS_TIMEOUT_S)
    assert collector._metrics_error == "msb metrics failed"
    # The timeout bounded the wait: elapsed stays near the 10 s limit
    # (the wait itself is exact; the bound only guards against a hang).
    assert elapsed < 2 * METRICS_TIMEOUT_S


def test_dashboard_fills_cpu_count_from_the_saved_config() -> None:
    """spec.resources.cpus fills the CPU column the bulk report leaves empty."""
    from agent_circus.dashboard import DashboardCollector

    gateway = FakeGateway()
    gateway.sandboxes = [sandbox_entry("agents-demo")]
    gateway.saved_config_results["agents-demo"] = saved_config_spec(
        workspace="/home/user/project",
        ports=[("0.0.0.0", 7780, 7780, "tcp")],
        cpus=2,
    )
    gateway.metrics_result = {
        "agents-demo": SandboxMetrics(
            name="agents-demo",
            state="running",
            cpu_percent=80.0,
            cpu_count=None,
            memory_used_bytes=1000,
            memory_limit_bytes=2000,
        )
    }

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            pass

        def run(self, args: list[str], **kwargs: Any) -> Any:
            raise AssertionError("the invoker must not run list/inspect/metrics")

    async def no_router(forward: object) -> None:
        return None

    collector = DashboardCollector(
        FakeInvoker(Path("/fake")),
        8080,
        clock=lambda: 1000.0,
        router_fetch=no_router,
        backend=gateway,
    )

    async def collect() -> Any:
        views, _generated_at, refresh_error, metrics_error = await collector.sandboxes()
        return views, refresh_error, metrics_error

    views, refresh_error, metrics_error = asyncio.run(collect())

    assert refresh_error is None
    assert metrics_error is None
    assert len(views) == 1
    resources = views[0]["resources"]
    assert resources is not None
    assert resources["cpu_count"] == 2
    assert resources["cpu_percent"] == pytest.approx(80.0)


def test_dashboard_keeps_the_sample_when_the_config_has_no_cpus() -> None:
    """Without spec.resources.cpus the sample stays, and the column stays empty."""
    from agent_circus.dashboard import DashboardCollector

    gateway = FakeGateway()
    gateway.sandboxes = [sandbox_entry("agents-demo")]
    gateway.saved_config_results["agents-demo"] = saved_config_spec(
        workspace="/home/user/project",
        ports=[("0.0.0.0", 7780, 7780, "tcp")],
        cpus=None,
    )
    gateway.metrics_result = {
        "agents-demo": SandboxMetrics(
            name="agents-demo",
            state="running",
            cpu_percent=80.0,
            cpu_count=None,
        )
    }

    class FakeInvoker:
        def __init__(self, binary: Path) -> None:
            pass

        def run(self, args: list[str], **kwargs: Any) -> Any:
            raise AssertionError("the invoker must not run list/inspect/metrics")

    async def no_router(forward: object) -> None:
        return None

    collector = DashboardCollector(
        FakeInvoker(Path("/fake")),
        8080,
        clock=lambda: 1000.0,
        router_fetch=no_router,
        backend=gateway,
    )

    async def collect() -> Any:
        views, _generated_at, refresh_error, metrics_error = await collector.sandboxes()
        return views, refresh_error, metrics_error

    views, refresh_error, metrics_error = asyncio.run(collect())

    assert refresh_error is None
    assert metrics_error is None
    assert views[0]["resources"]["cpu_count"] is None
    assert views[0]["resources"]["cpu_percent"] == pytest.approx(80.0)
