"""Tests for the dashboard data collector (agent_circus.dashboard)."""

import asyncio
import contextlib
import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from agent_circus.dashboard import (
    REFRESH_INTERVAL_S,
    DashboardCollector,
    InspectFacts,
    RouterStatus,
    build_daemon_views,
    build_sandbox_resources,
    build_sandbox_view,
    fetch_router_status,
    inspect_facts,
    parse_router_status_response,
)
from agent_circus.exceptions import ConfigurationError
from agent_circus.sandbox import (
    SandboxInfo,
    SandboxMetrics,
    build_metrics_args,
    inspect_resources_cpus,
    parse_metrics_output,
)

TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "agent_circus"
    / "templates"
    / "circus_router.py"
)


def _load_router_module():
    spec = importlib.util.spec_from_file_location("circus_router_dash", TEMPLATE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _status_response(payload: dict) -> bytes:
    body = json.dumps(payload).encode()
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )


def test_parse_router_status_response_ok():
    raw = _status_response(
        {
            "api": 1,
            "started_at": 123.5,
            "routes": {"web": 4096},
            "reachable": {"web": True},
            "daemon_status": "web 0 true true 42 10\n",
        }
    )
    status = parse_router_status_response(raw)
    assert status is not None
    assert status.started_at == pytest.approx(123.5)
    assert status.routes == {"web": 4096}
    assert status.reachable == {"web": True}
    assert status.daemon_status == "web 0 true true 42 10\n"


def test_parse_router_status_response_non_200_is_none():
    router = _load_router_module()
    raw = router.error_response(400, "Bad Request", "Missing or invalid Host header")
    assert parse_router_status_response(raw) is None


def test_parse_router_status_response_wrong_api_is_none():
    raw = _status_response({"api": 2, "routes": {}, "reachable": {}})
    assert parse_router_status_response(raw) is None


def test_parse_router_status_response_ignores_bad_entries():
    raw = _status_response(
        {
            "api": 1,
            "started_at": "not-a-number",
            "routes": {"web": 4096, "bad": "x"},
            "reachable": {"web": True, "bad": "yes"},
            "daemon_status": 42,
        }
    )
    status = parse_router_status_response(raw)
    assert status is not None
    assert status.routes == {"web": 4096}
    assert status.reachable == {"web": True}
    assert status.started_at is None
    assert status.daemon_status is None
    assert status.filesystems == {}


def test_parse_router_status_response_without_filesystems_still_parses():
    """An old router payload without the optional filesystems object."""
    raw = _status_response({"api": 1, "started_at": 1, "routes": {}})
    status = parse_router_status_response(raw)
    assert status is not None
    assert status.filesystems == {}


def test_parse_router_status_response_accepts_valid_filesystems():
    raw = _status_response(
        {
            "api": 1,
            "routes": {},
            "filesystems": {
                "/var/lib/docker": {
                    "total_bytes": 100,
                    "used_bytes": 10,
                    "available_bytes": 80,
                }
            },
        }
    )
    status = parse_router_status_response(raw)
    assert status is not None
    assert status.filesystems == {
        "/var/lib/docker": {
            "total_bytes": 100,
            "used_bytes": 10,
            "available_bytes": 80,
        }
    }


@pytest.mark.parametrize(
    "entry",
    [
        "not-an-object",
        {},
        {"total_bytes": True, "used_bytes": 1, "available_bytes": 1},
        {"total_bytes": -1, "used_bytes": 1, "available_bytes": 1},
        {"total_bytes": 1.5, "used_bytes": 1, "available_bytes": 1},
        {"total_bytes": 1, "used_bytes": 1},
    ],
)
def test_parse_router_status_response_drops_malformed_filesystem_entries(entry):
    """A malformed optional entry never invalidates the whole response."""
    raw = _status_response(
        {
            "api": 1,
            "routes": {"web": 4096},
            "filesystems": {"/var/lib/docker": entry, "also-bad": 5},
        }
    )
    status = parse_router_status_response(raw)
    assert status is not None
    assert status.filesystems == {}
    assert status.routes == {"web": 4096}


def test_fetch_router_status_unreachable():
    sock = __import__("socket").socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    result = asyncio.run(fetch_router_status(("127.0.0.1", dead_port), timeout=0.5))
    assert result == "unreachable"


def test_fetch_router_status_against_real_router(tmp_path):
    async def scenario():
        router = _load_router_module()
        routes_file = tmp_path / "routes.json"
        routes_file.write_text(json.dumps({"web": 4096}))
        status_script = tmp_path / "status.sh"
        status_script.write_text('echo "web 0 true true 42 10"\n')
        server = await asyncio.start_server(
            lambda r, w: router.handle(
                r, w, router.Routes(str(routes_file)), str(status_script)
            ),
            "127.0.0.1",
            0,
        )
        port = server.sockets[0].getsockname()[1]
        try:
            return await fetch_router_status(("127.0.0.1", port))
        finally:
            server.close()
            await server.wait_closed()

    status = asyncio.run(scenario())
    assert isinstance(status, object) and not isinstance(status, str)
    assert status.routes == {"web": 4096}
    assert "web 0 true" in status.daemon_status


INSPECT_JSON = json.dumps(
    {
        "config": {
            "network": {
                "ports": [
                    {
                        "guest_port": 7780,
                        "host_bind": "127.0.0.1",
                        "host_port": 56263,
                        "protocol": "tcp",
                    },
                    {
                        "guest_port": 8000,
                        "host_bind": "127.0.0.1",
                        "host_port": 8000,
                        "protocol": "tcp",
                    },
                ]
            },
            "volumes": [
                {"type": "Bind", "host": "/home/u/src/foo", "guest": "/workspace"},
                {"type": "Bind", "host": "/home/u/.claude", "guest": "/root/.claude"},
            ],
        }
    }
)


def test_inspect_facts_finds_workspace_mount():
    facts = inspect_facts(INSPECT_JSON)
    assert facts.workspace == "/home/u/src/foo"
    assert len(facts.ports) == 2
    assert facts.ports[0] == ("127.0.0.1", 56263, 7780, "tcp")


def test_inspect_facts_raises_on_bad_output():
    with pytest.raises(ConfigurationError):
        inspect_facts("not json")


def test_inspect_resources_cpus_reads_the_host_shape():
    """The count comes from spec.resources.cpus (RESULTS.md, gap G1)."""
    output = json.dumps(
        {"config": {"resources": {"cpus": 2, "max_cpus": 2, "memory_mib": 2048}}}
    )
    assert inspect_resources_cpus(output) == 2


def test_inspect_facts_carries_the_cpu_count():
    output = json.dumps(
        {
            "config": {
                "network": {"ports": []},
                "resources": {"cpus": 4},
            }
        }
    )
    assert inspect_facts(output).cpus == 4


@pytest.mark.parametrize(
    "resources",
    [
        None,
        "2",
        {},
        {"cpus": 0},
        {"cpus": -2},
        {"cpus": True},
        {"cpus": 2.5},
        {"cpus": "2"},
        {"memory_mib": 2048},
    ],
)
def test_inspect_resources_cpus_returns_none_for_odd_values(resources):
    config = {} if resources is None else {"resources": resources}
    output = json.dumps({"config": config})
    assert inspect_resources_cpus(output) is None


def test_inspect_resources_cpus_returns_none_on_bad_output():
    assert inspect_resources_cpus("not json") is None


def test_inspect_resources_cpus_returns_none_without_config():
    # An inspect document without a config object (and the SDK
    # gateway's spec-only shape is wrapped before it reaches here).
    assert inspect_resources_cpus(json.dumps({})) is None


def _router_status(**overrides) -> RouterStatus:
    defaults: dict[str, Any] = {
        "started_at": 1000.0,
        "routes": {"web": 4096},
        "reachable": {"web": True},
        "daemon_status": "web 0 true true 5400 60\nworker 1 false false 10 5\n",
        "filesystems": {},
    }
    defaults.update(overrides)
    return RouterStatus(
        started_at=defaults["started_at"],
        routes=defaults["routes"],
        reachable=defaults["reachable"],
        daemon_status=defaults["daemon_status"],
        filesystems=defaults["filesystems"],
    )


def test_build_daemon_views_merges_routes_and_status():
    status = _router_status(
        routes={"web": 4096},
        reachable={"web": True},
        daemon_status="web 0 true true 5400 60\nworker 1 false false 10 5\n",
    )
    views = build_daemon_views(status, "agents-foo", 7700)
    assert [v["name"] for v in views] == ["web", "worker"]
    web, worker = views
    assert web["port"] == 4096 and web["exposed"] is True
    assert web["url"] == "http://web.agents-foo.localhost:7700/"
    assert web["state"] == "running" and web["pid"] is not None
    assert web["uptime_s"] == 60
    assert web["reachable"] is True
    # A daemon known only from the status script: not exposed.
    assert worker["port"] is None and worker["exposed"] is False
    assert worker["url"] is None
    assert worker["state"] == "failed"
    assert worker["reachable"] is None
    # A route without status output is still listed.
    status = _router_status(
        routes={"web": 4096, "api": 5000},
        reachable={"web": True, "api": False},
        daemon_status=None,
    )
    views = build_daemon_views(status, "agents-foo", 7700)
    api = next(v for v in views if v["name"] == "api")
    assert api["exposed"] is True
    assert api["state"] == "unknown"
    assert api["pid"] is None and api["uptime_s"] is None
    assert api["reachable"] is False


def _sandbox_view(router, *, running=True, managed=True):
    info = SandboxInfo(
        name="agents-foo" if managed else "other-thing",
        status="Running" if running else "Stopped",
        created_at=1763300000.0,
    )
    return build_sandbox_view(info, inspect_facts(INSPECT_JSON), router, 7700)


def test_build_sandbox_view_router_states():
    assert _sandbox_view(None, running=False)["router"]["state"] == "stopped"
    facts = InspectFacts(
        ports=(("127.0.0.1", 8000, 8000, "tcp"),), workspace="/home/u/src/foo"
    )
    info = SandboxInfo(name="agents-foo", status="Running", created_at=1.0)
    view = build_sandbox_view(info, facts, None, 7700)
    assert view["router"]["state"] == "no-router"
    assert _sandbox_view("unreachable")["router"]["state"] == "unreachable"
    assert _sandbox_view("outdated")["router"]["state"] == "outdated"
    assert _sandbox_view(_router_status())["router"]["state"] == "ok"


def test_build_sandbox_view_hides_router_forward_from_ports():
    view = _sandbox_view(_router_status())
    ports = [(p["guest_port"], p["protocol"]) for p in view["ports"]]
    assert (7780, "tcp") not in ports
    assert (8000, "tcp") in ports
    assert view["router"]["address"] == "127.0.0.1:56263"


def test_build_sandbox_view_daemons_only_for_ok():
    view = _sandbox_view(_router_status())
    assert len(view["daemons"]) == 2
    view = _sandbox_view("outdated")
    assert view["daemons"] == []


def test_build_hints_stopped():
    view = _sandbox_view(None, running=False)
    assert view["router"]["state"] == "stopped"
    hint = view["hints"][0]
    assert hint["level"] == "info"
    assert hint["command"] == "cd /home/u/src/foo && agent-circus up"


def test_build_hints_no_router():
    view = _sandbox_view(None, running=True)
    assert view["router"]["state"] == "no-router"
    hint = view["hints"][0]
    assert hint["level"] == "warning"
    assert "rm -f && agent-circus up" in hint["command"]


def test_build_hints_unreachable():
    view = _sandbox_view("unreachable")
    hint = view["hints"][0]
    assert hint["level"] == "error"
    assert hint["command"] == "cd /home/u/src/foo && agent-circus up"


def test_build_hints_outdated():
    view = _sandbox_view("outdated")
    hint = view["hints"][0]
    assert hint["level"] == "info"
    assert "older than this agent-circus" in hint["text"]


def test_build_hints_failed_daemon():
    view = _sandbox_view(_router_status())
    failed = [h for h in view["hints"] if h["level"] == "error"]
    assert len(failed) == 1
    assert "Daemon worker failed" in failed[0]["text"]
    assert failed[0]["command"].endswith("agent-circus daemon restart worker")


def test_build_hints_not_listening():
    status = _router_status(
        routes={"web": 4096},
        reachable={"web": False},
        daemon_status="web 0 true true 60 60\n",
    )
    view = _sandbox_view(status)
    hint = view["hints"][0]
    assert hint["level"] == "warning"
    assert "does not listen on port 4096" in hint["text"]
    assert hint["command"].endswith("agent-circus daemon logs web")


def test_build_hints_stopped_daemon():
    status = _router_status(
        routes={"web": 4096},
        reachable={"web": True},
        daemon_status="web 0 false false 30 30\n",
    )
    view = _sandbox_view(status)
    hint = view["hints"][0]
    assert hint["level"] == "info"
    assert hint["command"].endswith("agent-circus daemon start web")


def test_build_hints_missing_metrics_suggests_restart():
    info = SandboxInfo(name="agents-foo", status="Running", created_at=1.0)
    view = build_sandbox_view(
        info, inspect_facts(INSPECT_JSON), "outdated", 7700, metrics_missing=True
    )
    hints = [h for h in view["hints"] if "metrics" in h["text"]]
    assert len(hints) == 1
    assert hints[0]["level"] == "info"
    assert "host suspend" in hints[0]["text"]
    assert hints[0]["command"] == (
        "cd /home/u/src/foo && agent-circus stop && agent-circus start"
    )


def test_build_hints_missing_metrics_ignored_for_stopped_sandbox():
    info = SandboxInfo(name="agents-foo", status="Stopped", created_at=1.0)
    view = build_sandbox_view(
        info, inspect_facts(INSPECT_JSON), None, 7700, metrics_missing=True
    )
    assert all("metrics" not in h["text"] for h in view["hints"])


def test_build_hints_quotes_workspace_with_spaces():
    facts = InspectFacts(
        ports=(),
        workspace="/home/u/My Stuff",
        binds=(("/home/u/My Stuff", "/workspace"),),
    )
    info = SandboxInfo(name="agents-foo", status="Stopped", created_at=1.0)
    view = build_sandbox_view(info, facts, None, 7700)
    assert view["hints"][0]["command"].startswith("cd '/home/u/My Stuff' && ")


def test_build_hints_none_for_unmanaged_sandbox():
    info = SandboxInfo(name="other-thing", status="Stopped", created_at=1.0)
    view = build_sandbox_view(info, None, None, 7700)
    assert view["managed"] is False
    assert view["project"] is None
    assert view["hints"] == []


def test_prefixed_sandbox_without_project_root_mount_is_unmanaged():
    """The agents- prefix alone does not make a sandbox managed."""
    facts = InspectFacts(ports=(), workspace=None, binds=())
    info = SandboxInfo(name="agents-test", status="Running", created_at=1.0)
    view = build_sandbox_view(info, facts, None, 7700)
    assert view["managed"] is False


def test_prefixed_sandbox_with_ambiguous_project_root_mounts_is_unmanaged():
    facts = InspectFacts(
        ports=(),
        workspace="/a",
        binds=(("/a", "/workspace"), ("/b", "/workspace")),
    )
    info = SandboxInfo(name="agents-test", status="Running", created_at=1.0)
    view = build_sandbox_view(info, facts, None, 7700)
    assert view["managed"] is False


def test_prefixed_sandbox_with_single_project_root_mount_is_managed():
    facts = InspectFacts(
        ports=(),
        workspace="/home/u/src/foo",
        binds=(("/home/u/src/foo", "/workspace"),),
    )
    info = SandboxInfo(name="agents-foo", status="Running", created_at=1.0)
    view = build_sandbox_view(info, facts, None, 7700)
    assert view["managed"] is True
    assert view["project"] == "foo"


def test_invalid_project_name_behind_prefix_is_unmanaged():
    facts = InspectFacts(ports=(), workspace="/w", binds=(("/w", "/workspace"),))
    info = SandboxInfo(name="agents-With-Caps", status="Running", created_at=1.0)
    view = build_sandbox_view(info, facts, None, 7700)
    assert view["managed"] is False


# ---- msb metrics parsing ----------------------------------------------------


def test_build_metrics_args_is_bulk_json():
    assert build_metrics_args() == ["metrics", "--format", "json"]


def _metrics_record(**overrides):
    """One valid msb metrics record, fields overridable.

    Current msb releases put metric fields at the top level. ``report``
    overrides replace those fields for malformed and partial fixtures.
    """
    report = {
        "timestamp": "2026-11-27T12:00:00Z",
        "cpu_percent": 80.0,
        "memory_bytes": 536870912,
        "memory_limit_bytes": 1073741824,
        "upper_used_bytes": 2147483648,
        "upper_free_bytes": 6442450944,
    }
    report = overrides.pop("report", report)
    overrides.setdefault("cpus", 2)
    entry = {"name": "agents-foo", "state": "running", **report}
    entry.update(overrides)
    return entry


def test_parse_metrics_output_empty_array():
    assert parse_metrics_output("[]") == {}


def test_parse_metrics_output_valid_record():
    metrics = parse_metrics_output(json.dumps([_metrics_record()]))
    assert set(metrics) == {"agents-foo"}
    m = metrics["agents-foo"]
    assert isinstance(m, SandboxMetrics)
    assert m.state == "running"
    assert m.cpu_percent == pytest.approx(80.0)
    assert m.cpu_count == 2
    assert m.memory_used_bytes == 536870912
    assert m.memory_limit_bytes == 1073741824
    assert m.root_used_bytes == 2147483648
    assert m.root_free_bytes == 6442450944


def test_parse_metrics_output_accepts_legacy_nested_record():
    entry = _metrics_record()
    report = {
        key: entry.pop(key)
        for key in (
            "timestamp",
            "cpu_percent",
            "memory_bytes",
            "memory_limit_bytes",
            "upper_used_bytes",
            "upper_free_bytes",
        )
    }
    entry["metrics"] = report
    metrics = parse_metrics_output(json.dumps([entry]))
    assert metrics["agents-foo"].cpu_percent == pytest.approx(80.0)


def test_parse_metrics_output_keeps_valid_drops_invalid_records():
    document = [
        _metrics_record(),
        "not-an-object",
        {"name": "", "state": "running", "metrics": {}},
        {"name": "agents-x", "state": "exited"},
        {"name": "agents-z", "state": "running", "cpu_percent": True},
        {"name": "agents-z", "state": "running", "cpu_percent": 5},
    ]
    metrics = parse_metrics_output(json.dumps(document))
    assert set(metrics) == {"agents-foo", "agents-z"}
    assert metrics["agents-z"].cpu_percent == 5


def test_parse_metrics_output_accepts_stalled_state():
    metrics = parse_metrics_output(json.dumps([_metrics_record(state="stalled")]))
    assert metrics["agents-foo"].state == "stalled"


def test_parse_metrics_output_missing_disk_fields_gives_none():
    report = {"cpu_percent": 1, "memory_bytes": 10, "memory_limit_bytes": 20}
    metrics = parse_metrics_output(json.dumps([_metrics_record(report=report)]))
    m = metrics["agents-foo"]
    assert m.root_used_bytes is None
    assert m.root_free_bytes is None


@pytest.mark.parametrize(
    "report",
    [
        {"cpu_percent": True},
        {"cpu_percent": -1},
        {"cpu_percent": float("nan")},
        {"cpu_percent": float("inf")},
        {"memory_bytes": True},
        {"memory_bytes": -1},
        {"memory_bytes": 1.5},
        {"memory_limit_bytes": -5},
        {"upper_used_bytes": True},
        {"upper_free_bytes": -1},
    ],
)
def test_parse_metrics_output_rejects_invalid_field_values(report):
    metrics = parse_metrics_output(json.dumps([_metrics_record(report=report)]))
    assert metrics == {}


@pytest.mark.parametrize("cpus", [0, -2, True, 2.5, "2"])
def test_parse_metrics_output_rejects_invalid_top_level_cpus(cpus):
    metrics = parse_metrics_output(json.dumps([_metrics_record(cpus=cpus)]))
    assert metrics == {}


def test_parse_metrics_output_missing_cpus_keeps_sample_without_cpu_count():
    entry = _metrics_record()
    del entry["cpus"]
    metrics = parse_metrics_output(json.dumps([entry]))
    m = metrics["agents-foo"]
    assert m.cpu_percent == pytest.approx(80.0)
    assert m.cpu_count is None


def test_parse_metrics_output_invalid_cpus_drops_only_own_record():
    document = [
        _metrics_record(name="agents-bad", cpus=0),
        _metrics_record(name="agents-good"),
    ]
    metrics = parse_metrics_output(json.dumps(document))
    assert set(metrics) == {"agents-good"}
    assert metrics["agents-good"].cpu_count == 2


def test_parse_metrics_output_zero_values_are_valid():
    report = {
        "cpu_percent": 0,
        "memory_bytes": 0,
        "memory_limit_bytes": 0,
        "upper_used_bytes": 0,
        "upper_free_bytes": 0,
    }
    metrics = parse_metrics_output(json.dumps([_metrics_record(report=report)]))
    assert metrics["agents-foo"].cpu_percent == pytest.approx(0.0)
    assert metrics["agents-foo"].memory_used_bytes == 0


def test_parse_metrics_output_invalid_document_raises():
    with pytest.raises(ConfigurationError):
        parse_metrics_output("not json")
    with pytest.raises(ConfigurationError):
        parse_metrics_output(json.dumps({"sandboxes": []}))


# ---- sandbox resources joining ----------------------------------------------


def test_build_sandbox_resources_none_for_stopped_sandbox():
    metrics = SandboxMetrics(name="agents-foo", state="running", cpu_percent=1.0)
    assert build_sandbox_resources(False, metrics, None, 1000.0) is None


def test_build_sandbox_resources_none_without_any_source():
    assert build_sandbox_resources(True, None, None, 1000.0) is None


def test_build_sandbox_resources_full_contract():
    metrics = SandboxMetrics(
        name="agents-foo",
        state="running",
        cpu_percent=80.0,
        cpu_count=2,
        memory_used_bytes=536870912,
        memory_limit_bytes=1073741824,
        root_used_bytes=2147483648,
        root_free_bytes=6442450944,
    )
    router = _router_status(
        filesystems={
            "/var/lib/docker": {
                "total_bytes": 10737418240,
                "used_bytes": 1073741824,
                "available_bytes": 8589934592,
            }
        }
    )
    resources = build_sandbox_resources(True, metrics, router, 1795780800.0)
    assert resources == {
        "sample_state": "running",
        "sampled_at": 1795780800.0,
        "cpu_percent": 80.0,
        "cpu_count": 2,
        "memory_used_bytes": 536870912,
        "memory_available_bytes": 536870912,
        "memory_limit_bytes": 1073741824,
        "disks": [
            {
                "id": "root",
                "label": "Root disk",
                "mount": "/",
                "used_bytes": 2147483648,
                "available_bytes": 6442450944,
                "total_bytes": 8589934592,
            },
            {
                "id": "docker",
                "label": "Docker disk",
                "mount": "/var/lib/docker",
                "used_bytes": 1073741824,
                "available_bytes": 8589934592,
                "total_bytes": 10737418240,
            },
        ],
    }


def test_build_sandbox_resources_partial_host_sample():
    """A host sample without disk values keeps only host fields."""
    metrics = SandboxMetrics(
        name="agents-foo", state="running", cpu_percent=50.0, cpu_count=1
    )
    resources = build_sandbox_resources(True, metrics, None, 1000.0)
    assert resources is not None
    assert resources["disks"] == []
    assert resources["cpu_percent"] == pytest.approx(50.0)
    assert resources["memory_used_bytes"] is None
    assert resources["memory_available_bytes"] is None


def test_build_sandbox_resources_memory_available_clamped_at_zero():
    metrics = SandboxMetrics(
        name="agents-foo",
        state="running",
        memory_used_bytes=2000,
        memory_limit_bytes=1000,
    )
    resources = build_sandbox_resources(True, metrics, None, 1000.0)
    assert resources is not None
    assert resources["memory_available_bytes"] == 0


def test_build_sandbox_resources_keeps_docker_disk_when_metrics_fail():
    router = _router_status(
        filesystems={
            "/var/lib/docker": {
                "total_bytes": 100,
                "used_bytes": 10,
                "available_bytes": 80,
            }
        }
    )
    resources = build_sandbox_resources(True, None, router, 1000.0)
    assert resources is not None
    assert resources["sample_state"] == "running"  # fresh router proves liveness
    assert resources["cpu_percent"] is None
    assert resources["disks"] == [
        {
            "id": "docker",
            "label": "Docker disk",
            "mount": "/var/lib/docker",
            "used_bytes": 10,
            "available_bytes": 80,
            "total_bytes": 100,
        }
    ]


def test_build_sandbox_resources_stalled_state_is_reported():
    metrics = SandboxMetrics(name="agents-foo", state="stalled", cpu_percent=1.0)
    resources = build_sandbox_resources(True, metrics, None, 1000.0)
    assert resources is not None
    assert resources["sample_state"] == "stalled"


def test_build_sandbox_resources_ignores_unreported_docker_mount():
    """A router without the docker entry reports no docker disk."""
    metrics = SandboxMetrics(name="agents-foo", state="running", cpu_percent=1.0)
    resources = build_sandbox_resources(True, metrics, _router_status(), 1000.0)
    assert resources is not None
    assert [d["id"] for d in resources["disks"]] == []


class FakeInvoker:
    """Counts list/inspect/metrics calls; scripted outputs for the collector."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path = Path("/fake")) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[0] == "list":
            return SimpleNamespace(
                returncode=self.behavior.get("list_rc", 0),
                stdout=self.behavior.get("list_output", "[]"),
                stderr=self.behavior.get("list_stderr", ""),
            )
        if args[0] == "inspect":
            outputs = self.behavior.get("inspect_outputs")
            stdout = (
                outputs.get(args[1], "")
                if outputs is not None
                else self.behavior.get("inspect_json", INSPECT_JSON)
            )
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        if args[0] == "metrics":
            return SimpleNamespace(
                returncode=self.behavior.get("metrics_rc", 0),
                stdout=self.behavior.get("metrics_output", "[]"),
                stderr=self.behavior.get("metrics_stderr", ""),
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _collector(fake_clock=None, invoker=None, router_fetch=None, sleep=None):
    clock = fake_clock if fake_clock is not None else {"now": 1000.0}
    invoker = invoker if invoker is not None else FakeInvoker()
    if router_fetch is None:

        async def router_fetch(address, timeout=2.0):
            return _router_status()

    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    from conftest import CallsGateway

    backend = CallsGateway(invoker.run)
    collector = DashboardCollector(
        invoker,
        7700,
        clock=lambda: clock["now"],
        router_fetch=router_fetch,
        backend=backend,
        **kwargs,
    )
    return collector, clock, invoker


def test_collector_caches_within_interval():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        )
    }
    collector, clock, _invoker = _collector()

    async def scenario():
        first = await collector.sandboxes()
        clock["now"] += 1.0
        second = await collector.sandboxes()
        clock["now"] += 5.0
        third = await collector.sandboxes()
        return first, second, third

    first, second, third = asyncio.run(scenario())
    assert first[1] == second[1] == pytest.approx(1000.0)
    assert third[1] == pytest.approx(1006.0)
    list_calls = [c for c in FakeInvoker.behavior["calls"] if c[0] == "list"]
    assert len(list_calls) == 2  # one initial, one after the interval
    assert len(first[0]) == 1
    assert first[0][0]["name"] == "agents-foo"
    assert first[2] is None


def test_collector_reuses_inspect_cache_for_same_created_at():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 42.0}]
        )
    }
    collector, clock, _invoker = _collector()
    FakeInvoker.behavior["list_output"] = json.dumps(
        [{"name": "agents-foo", "status": "Running", "created_at": 42.0}]
    )

    async def scenario():
        await collector.sandboxes()
        clock["now"] += 10.0
        await collector.sandboxes()
        clock["now"] += 10.0
        await collector.sandboxes()

    asyncio.run(scenario())
    inspect_calls = [c for c in FakeInvoker.behavior["calls"] if c[0] == "inspect"]
    assert len(inspect_calls) == 1  # cached across refreshes


def test_collector_keeps_old_views_and_reports_list_error():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        )
    }
    collector, clock, _invoker = _collector()

    async def scenario():
        first = await collector.sandboxes()
        FakeInvoker.behavior["list_rc"] = 1
        FakeInvoker.behavior["list_stderr"] = "boom\nmore"
        clock["now"] += 10.0
        second = await collector.sandboxes()
        return first, second

    first, second = asyncio.run(scenario())
    assert first[0] and second[0] == first[0]  # views kept
    assert second[2] == "msb list failed: boom"


def test_collector_omits_foreign_vms_from_response():
    """Plain, malformed, and mount-less prefixed VMs never reach the data."""
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-good", "status": "Running", "created_at": 1.0},
                {"name": "database-test", "status": "Running", "created_at": 2.0},
                {"name": "agents-", "status": "Running", "created_at": 3.0},
                {"name": "agents-bare", "status": "Running", "created_at": 4.0},
                {"name": "agents-With-Caps", "status": "Running", "created_at": 5.0},
            ]
        ),
        "inspect_outputs": {
            "agents-good": json.dumps(
                {
                    "config": {
                        "spec": {
                            "mounts": [
                                {"type": "Bind", "host": "/w", "guest": "/workspace"}
                            ]
                        }
                    }
                }
            ),
            # The foreign VMs get inspect answers that classify as
            # invalid: the plain name fails the name rule, the bare and
            # malformed names fail extraction, and the capitalized one
            # is not a canonical project name.
            "database-test": json.dumps({"config": {}}),
            "agents-": json.dumps({"config": {}}),
            "agents-bare": json.dumps({"config": {}}),
            "agents-With-Caps": json.dumps(
                {
                    "config": {
                        "spec": {
                            "mounts": [
                                {"type": "Bind", "host": "/w", "guest": "/workspace"}
                            ]
                        }
                    }
                }
            ),
        },
    }
    FakeInvoker.behavior["metrics_output"] = json.dumps(
        [
            _metrics_entry("agents-good"),
            _metrics_entry("database-test"),
            _metrics_entry("agents-bare"),
        ]
    )
    collector, _, _invoker = _collector()
    views, _, _, _ = asyncio.run(collector.sandboxes())
    assert [v["name"] for v in views] == ["agents-good"]
    # The resource history records projects only, too.
    assert list(collector.history_snapshot()) == ["agents-good"]


def test_collector_omits_prefixed_vm_without_workspace_mount():
    """A prefixed VM whose inspect has no /workspace bind is absent."""
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-good", "status": "Running", "created_at": 1.0},
                {"name": "agents-orphan", "status": "Running", "created_at": 2.0},
            ]
        ),
        "inspect_outputs": {
            "agents-good": json.dumps(
                {
                    "config": {
                        "spec": {
                            "mounts": [
                                {"type": "Bind", "host": "/w", "guest": "/workspace"}
                            ]
                        }
                    }
                }
            ),
            # The orphan has mounts, but none at the canonical root.
            "agents-orphan": json.dumps(
                {
                    "config": {
                        "spec": {
                            "mounts": [{"type": "Bind", "host": "/x", "guest": "/data"}]
                        }
                    }
                }
            ),
        },
    }
    collector, _, _ = _collector()
    views, _, _, _ = asyncio.run(collector.sandboxes())
    assert [v["name"] for v in views] == ["agents-good"]


def test_collector_sorts_managed_running_first():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "other-x", "status": "Running", "created_at": 1.0},
                {"name": "agents-b", "status": "Stopped", "created_at": 2.0},
                {"name": "agents-a", "status": "Running", "created_at": 3.0},
            ]
        ),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {"type": "Bind", "host": "/w", "guest": "/workspace"}
                        ]
                    }
                }
            }
        ),
    }
    collector, _, _ = _collector()
    views, _, _, _ = asyncio.run(collector.sandboxes())
    # The plain VM "other-x" is filtered out before the response.
    assert [v["name"] for v in views] == ["agents-a", "agents-b"]


_METRICS_REPORT = {
    "cpu_percent": 80.0,
    "memory_bytes": 536870912,
    "memory_limit_bytes": 1073741824,
    "upper_used_bytes": 2147483648,
    "upper_free_bytes": 6442450944,
}


def _metrics_entry(name, state="running", report=None, cpus=2):
    """One msb metrics record for a collector fixture.

    ``cpus`` defaults to a two-core sandbox; ``cpus=None`` omits the
    field, as msb does when the count is unknown.
    """
    if report is None:
        report = _METRICS_REPORT
    entry = {"name": name, "state": state, **report}
    if cpus is not None:
        entry["cpus"] = cpus
    return entry


def test_collector_runs_one_bulk_metrics_command_for_all_sandboxes():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-a", "status": "Running", "created_at": 1.0},
                {"name": "agents-b", "status": "Running", "created_at": 2.0},
            ]
        ),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {"type": "Bind", "host": "/w", "guest": "/workspace"}
                        ]
                    }
                }
            }
        ),
        "metrics_output": json.dumps(
            [
                _metrics_entry("agents-a"),
                _metrics_entry("agents-b", report={"cpu_percent": 10.0}, cpus=None),
            ]
        ),
    }
    collector, _, invoker = _collector()
    views, _, _, metrics_error = asyncio.run(collector.sandboxes())
    assert metrics_error is None
    metrics_calls = [c for c in invoker.behavior["calls"] if c[0] == "metrics"]
    assert len(metrics_calls) == 1
    by_name = {v["name"]: v for v in views}
    assert by_name["agents-a"]["resources"]["cpu_percent"] == pytest.approx(80.0)
    assert by_name["agents-a"]["resources"]["memory_available_bytes"] == 536870912
    assert by_name["agents-a"]["resources"]["sampled_at"] == pytest.approx(1000.0)
    assert by_name["agents-b"]["resources"]["cpu_count"] is None


def test_collector_stopped_sandbox_has_no_resources():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-a", "status": "Running", "created_at": 1.0},
                {"name": "agents-b", "status": "Stopped", "created_at": 2.0},
            ]
        ),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {"type": "Bind", "host": "/w", "guest": "/workspace"}
                        ]
                    }
                }
            }
        ),
        "metrics_output": json.dumps(
            [
                _metrics_entry("agents-a"),
                # msb may still report a terminal sample for a stopped
                # sandbox; the view must not use it.
                _metrics_entry("agents-b"),
            ]
        ),
    }
    collector, _, _ = _collector()
    views, _, _, _ = asyncio.run(collector.sandboxes())
    by_name = {v["name"]: v for v in views}
    assert by_name["agents-b"]["running"] is False
    assert by_name["agents-b"]["resources"] is None


def test_collector_joins_router_docker_disk_into_resources():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_output": json.dumps([_metrics_entry("agents-foo")]),
    }

    async def router_fetch(address, timeout=2.0):
        return _router_status(
            filesystems={
                "/var/lib/docker": {
                    "total_bytes": 100,
                    "used_bytes": 10,
                    "available_bytes": 80,
                }
            }
        )

    collector, _, _ = _collector(router_fetch=router_fetch)
    views, _, _, _ = asyncio.run(collector.sandboxes())
    disks = views[0]["resources"]["disks"]
    assert [d["id"] for d in disks] == ["root", "docker"]


def test_collector_metrics_failure_is_isolated():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_rc": 1,
        "metrics_stderr": "secret host path /var/lib/foo\n",
    }
    collector, _, _ = _collector()
    views, _, refresh_error, metrics_error = asyncio.run(collector.sandboxes())
    assert views and views[0]["name"] == "agents-foo"
    assert views[0]["daemons"] is not None
    assert views[0]["resources"] is None
    assert refresh_error is None
    assert metrics_error is not None
    assert "/var/lib/foo" not in metrics_error
    assert "msb metrics" in metrics_error


def test_collector_metrics_bad_document_is_safe_error():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_output": "{not json",
    }
    collector, _, _ = _collector()
    views, _, _, metrics_error = asyncio.run(collector.sandboxes())
    assert views and views[0]["resources"] is None
    assert metrics_error == "msb metrics returned unusable output"


def test_collector_warns_when_running_sandbox_has_no_metrics_record():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_output": "[]",
    }
    collector, _, _ = _collector()
    views, _, refresh_error, metrics_error = asyncio.run(collector.sandboxes())
    assert views and views[0]["resources"] is None
    assert refresh_error is None
    assert metrics_error == "msb metrics returned no running sandbox records"


def _metrics_hints(view):
    """Hints of *view* about missing msb metrics."""
    return [h for h in view["hints"] if "metrics" in h["text"]]


def test_collector_hints_restart_for_running_sandbox_without_metrics_record():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-a", "status": "Running", "created_at": 1.0},
                {"name": "agents-b", "status": "Running", "created_at": 2.0},
            ]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_output": json.dumps([_metrics_entry("agents-a")]),
    }
    collector, _, _ = _collector()
    views, _, _, metrics_error = asyncio.run(collector.sandboxes())
    by_name = {v["name"]: v for v in views}
    assert metrics_error is None
    assert _metrics_hints(by_name["agents-a"]) == []
    assert len(_metrics_hints(by_name["agents-b"])) == 1


def test_collector_hints_restart_when_metrics_document_is_empty():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_output": "[]",
    }
    collector, _, _ = _collector()
    views, _, _, _ = asyncio.run(collector.sandboxes())
    assert len(_metrics_hints(views[0])) == 1


def test_collector_no_restart_hint_when_metrics_command_fails():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_rc": 1,
    }
    collector, _, _ = _collector()
    views, _, _, metrics_error = asyncio.run(collector.sandboxes())
    assert metrics_error == "msb metrics failed"
    assert _metrics_hints(views[0]) == []


def test_collector_metrics_cached_within_interval():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
    }
    collector, clock, invoker = _collector()

    async def scenario():
        await collector.sandboxes()
        clock["now"] += 1.0
        await collector.sandboxes()  # cached
        clock["now"] += 5.0
        await collector.sandboxes()  # stale, refreshes

    asyncio.run(scenario())
    metrics_calls = [c for c in invoker.behavior["calls"] if c[0] == "metrics"]
    assert len(metrics_calls) == 2


def test_collector_concurrent_callers_share_one_metrics_refresh():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
        "metrics_output": json.dumps([_metrics_entry("agents-foo")]),
    }
    collector, _, invoker = _collector()

    async def scenario():
        return await asyncio.gather(*(collector.sandboxes() for _ in range(4)))

    results = asyncio.run(scenario())
    metrics_calls = [c for c in invoker.behavior["calls"] if c[0] == "metrics"]
    assert len(metrics_calls) == 1
    assert all(r[3] is None for r in results)


# ---- resource history recording ---------------------------------------------


def _history_behavior(sandbox: str = "agents-foo") -> dict:
    return {
        "list_output": json.dumps(
            [{"name": sandbox, "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {"type": "Bind", "host": "/w", "guest": "/workspace"}
                        ]
                    }
                }
            }
        ),
        "metrics_output": json.dumps([_metrics_entry(sandbox)]),
    }


def test_collector_records_one_sample_per_successful_refresh():
    FakeInvoker.behavior = _history_behavior()
    collector, clock, _invoker = _collector()

    async def scenario():
        await collector.sandboxes()
        clock["now"] += 5.0
        await collector.sandboxes()
        clock["now"] += 5.0
        await collector.sandboxes()

    asyncio.run(scenario())
    samples = collector.history_snapshot()["agents-foo"]
    assert len(samples) == 3
    assert [s["sampled_at"] for s in samples] == [
        pytest.approx(1000.0),
        pytest.approx(1005.0),
        pytest.approx(1010.0),
    ]
    # The samples carry the same joined resources the API displays.
    assert samples[0]["cpu_percent"] == pytest.approx(80.0)
    assert samples[0]["sample_state"] == "running"


def test_collector_cached_reads_do_not_duplicate_samples():
    FakeInvoker.behavior = _history_behavior()
    collector, clock, _invoker = _collector()

    async def scenario():
        await collector.sandboxes()
        clock["now"] += 1.0  # within REFRESH_INTERVAL_S: cached read
        await collector.sandboxes()
        await collector.sandboxes()

    asyncio.run(scenario())
    assert len(collector.history_snapshot()["agents-foo"]) == 1


def test_collector_failed_refresh_does_not_duplicate_previous_sample():
    FakeInvoker.behavior = _history_behavior()
    collector, clock, _invoker = _collector()

    async def scenario():
        await collector.sandboxes()
        clock["now"] += 10.0
        FakeInvoker.behavior["list_rc"] = 1  # the refresh fails
        await collector.sandboxes()
        clock["now"] += 10.0
        FakeInvoker.behavior["list_rc"] = 0
        await collector.sandboxes()

    asyncio.run(scenario())
    samples = collector.history_snapshot()["agents-foo"]
    assert [s["sampled_at"] for s in samples] == [
        pytest.approx(1000.0),
        pytest.approx(1020.0),
    ]


def test_collector_history_scope_and_limit_pass_through():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-a", "status": "Running", "created_at": 1.0},
                {"name": "agents-b", "status": "Running", "created_at": 2.0},
            ]
        ),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {"type": "Bind", "host": "/w", "guest": "/workspace"}
                        ]
                    }
                }
            }
        ),
        "metrics_output": json.dumps(
            [_metrics_entry("agents-a"), _metrics_entry("agents-b")]
        ),
    }
    collector, clock, _invoker = _collector()

    async def scenario():
        for _ in range(5):
            await collector.sandboxes()
            clock["now"] += 5.0

    asyncio.run(scenario())
    scoped = collector.history_snapshot("agents-b", limit=2)
    assert list(scoped) == ["agents-b"]
    assert len(scoped["agents-b"]) == 2
    assert scoped["agents-b"][-1]["sampled_at"] == pytest.approx(1020.0)
    assert collector.history_snapshot("agents-unknown") == {}


# ---- background collection loop ----------------------------------------------


class RoundGate:
    """Deterministic pacing for collect_forever tests.

    sleep() records the interval and advances the optional clock dict,
    so every round performs a real refresh. After max_rounds rounds the
    gate parks the task in sleep(), where the test's cancel() catches
    it: no round can overtake the test and no real sleep ever runs.
    """

    def __init__(self, clock: dict | None = None, max_rounds: int = 1) -> None:
        self.rounds = 0
        self.intervals: list[float] = []
        self.clock = clock
        self.max_rounds = max_rounds
        self._cond = asyncio.Condition()
        self._park = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        if self.rounds >= self.max_rounds:
            # Park until the test cancels the collection task.
            await self._park.wait()
            return
        self.intervals.append(seconds)
        if self.clock is not None:
            self.clock["now"] += seconds
        self.rounds += 1
        async with self._cond:
            self._cond.notify_all()
        if self.rounds >= self.max_rounds:
            # The last round is complete: park inside this sleep so the
            # loop cannot start another refresh before the test cancels
            # the task.
            await self._park.wait()
            return
        await asyncio.sleep(0)  # let the test observe the round

    async def wait_for_round(self, number: int, timeout: float = 2.0) -> None:
        """Wait until *number* rounds completed."""

        async def wait_for_count() -> None:
            async with self._cond:
                await self._cond.wait_for(lambda: self.rounds >= number)

        await asyncio.wait_for(wait_for_count(), timeout)


def _loop_collector(gate: RoundGate, router_fetch=None):
    FakeInvoker.behavior = _history_behavior()
    clock = gate.clock if gate.clock is not None else {"now": 1000.0}
    gate.clock = clock  # the gate advances the same clock the collector reads

    async def router(address, timeout=2.0):
        return _router_status()

    return _collector(
        clock,
        router_fetch=router_fetch or router,
        sleep=gate.sleep,
    )


def _run_forever(collector, gate, rounds, *, router_fetch=None):
    """Run collect_forever for *rounds* rounds, then cancel it."""
    gate.max_rounds = rounds

    async def scenario():
        task = asyncio.get_running_loop().create_task(collector.collect_forever())
        await gate.wait_for_round(rounds)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task

    return asyncio.run(scenario())


def test_collect_forever_refreshes_repeatedly_without_a_request():
    clock = {"now": 1000.0}
    gate = RoundGate(clock)
    collector, _, _invoker = _loop_collector(gate)
    task = _run_forever(collector, gate, rounds=3)
    assert gate.rounds == 3
    assert all(s == pytest.approx(REFRESH_INTERVAL_S) for s in gate.intervals)
    list_calls = [c for c in FakeInvoker.behavior["calls"] if c[0] == "list"]
    assert len(list_calls) == 3  # every round refreshed; no HTTP request
    assert len(collector.history_snapshot()["agents-foo"]) == 3
    assert task.cancelled()  # prompt cancellation, no error


def test_collect_forever_survives_one_unexpected_exception():
    gate = RoundGate(clock={"now": 1000.0})
    calls = {"router": 0}

    async def flaky_router_fetch(address, timeout=2.0):
        calls["router"] += 1
        if calls["router"] == 2:
            raise RuntimeError("boom")
        return _router_status()

    collector, _, _ = _loop_collector(gate, router_fetch=flaky_router_fetch)
    # A router fetch only runs for a sandbox with a router port; the
    # history fixture has none, so this test inspects a ported one.
    FakeInvoker.behavior["inspect_json"] = INSPECT_JSON
    _run_forever(collector, gate, rounds=4)
    assert gate.rounds == 4  # the loop continued past the failure
    assert calls["router"] >= 4


def test_collect_forever_cancellation_logs_no_error(caplog):
    gate = RoundGate(max_rounds=1)
    collector, _, _ = _loop_collector(gate)

    async def scenario():
        task = asyncio.get_running_loop().create_task(collector.collect_forever())
        await gate.wait_for_round(1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


class LogInvoker:
    """Records list/inspect/exec calls; returns canned outputs."""

    behavior: ClassVar[dict] = {}

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[0] == "list":
            return SimpleNamespace(
                returncode=0, stdout=self.behavior["list_output"], stderr=""
            )
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("inspect_json", INSPECT_JSON),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="log line\n", stderr="")


def _log_collector(list_output=None):

    LogInvoker.behavior = {
        "list_output": list_output
        or json.dumps(
            [
                {"name": "agents-foo", "status": "Running", "created_at": 1.0},
            ]
        ),
        "inspect_json": INSPECT_JSON,
    }
    invoker = LogInvoker()
    clock = {"now": 0.0}

    async def router_fetch(address, timeout=2.0):
        return _router_status()

    from conftest import CallsGateway

    backend = CallsGateway(invoker.run)
    collector = DashboardCollector(
        invoker,
        7700,
        clock=lambda: clock["now"],
        router_fetch=router_fetch,
        backend=backend,
    )

    def prepare():
        async def run():
            await collector.sandboxes()

        asyncio.run(run())
        # Freeze the refresh cache so daemon_log does not re-run msb list.
        collector._generated_at = clock["now"] + 10_000.0

    return collector, invoker, clock, prepare


def test_collector_daemon_log_builds_exec_argv():
    collector, _invoker, _, prepare = _log_collector()
    prepare()
    text = asyncio.run(collector.daemon_log("agents-foo", "web", 50))
    assert text == "log line\n"
    args = next(c for c in LogInvoker.behavior["calls"] if c[0] == "exec")
    assert args[1] != "--tty" and args[1] != "--no-tty"  # tty=None
    joined = " ".join(args)
    assert "agents-foo" in joined
    assert "tail" in joined
    assert "-n" in joined and "50" in joined
    assert "current" in joined


def test_collector_router_log_tails_router_log_dir():
    collector, _invoker, _, prepare = _log_collector()
    prepare()
    asyncio.run(collector.daemon_log("agents-foo", "_router", 100))
    args = next(c for c in LogInvoker.behavior["calls"] if c[0] == "exec")
    joined = " ".join(args)
    assert "/var/log/circus-router/current" in joined
    assert "100" in joined


def test_collector_daemon_log_unknown_sandbox():
    collector, _, _, prepare = _log_collector()
    prepare()
    with pytest.raises(KeyError):
        asyncio.run(collector.daemon_log("agents-nope", "web", 10))


def test_collector_daemon_log_unknown_daemon():
    collector, _, _, prepare = _log_collector()
    prepare()
    with pytest.raises(KeyError):
        asyncio.run(collector.daemon_log("agents-foo", "nope", 10))


def test_collector_daemon_log_rejects_bad_daemon_name():
    collector, _, _, prepare = _log_collector()
    prepare()
    with pytest.raises(KeyError):
        asyncio.run(collector.daemon_log("agents-foo", "../etc", 10))


def test_running_managed_view_returns_view_with_workspace():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [{"name": "agents-foo", "status": "Running", "created_at": 1.0}]
        ),
        "inspect_json": INSPECT_JSON,
    }
    collector, _clock, _invoker = _collector()

    async def scenario():
        view = await collector.running_managed_view("agents-foo")
        return view

    view = asyncio.run(scenario())
    assert view is not None
    assert view["managed"] is True and view["running"] is True
    assert view["workspace"] == "/home/u/src/foo"


def test_running_managed_view_none_for_stopped_or_foreign():
    FakeInvoker.behavior = {
        "list_output": json.dumps(
            [
                {"name": "agents-stop", "status": "Stopped", "created_at": 1.0},
                {"name": "other-x", "status": "Running", "created_at": 2.0},
            ]
        ),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {"type": "Bind", "host": "/w", "guest": "/workspace"}
                        ]
                    }
                }
            }
        ),
    }
    collector, _clock, _invoker = _collector()

    async def scenario():
        stopped = await collector.running_managed_view("agents-stop")
        foreign = await collector.running_managed_view("other-x")
        missing = await collector.running_managed_view("agents-nope")
        return stopped, foreign, missing

    stopped, foreign, missing = asyncio.run(scenario())
    assert stopped is None
    assert foreign is None
    assert missing is None
