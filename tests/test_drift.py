"""Tests for the shared drift comparisons used by up/start and doctor.

Every rule is covered with matching and drifting inputs at the pure
level, and with one caller on each side (a lifecycle helper and a doctor
check) so a future rule change fails tests for both command paths.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from conftest import CallsGateway
from harness_helpers import builtin_selection

from agent_circus.config import ROUTER_GUEST_PORT, parse_config
from agent_circus.drift import (
    disk_drift_problems,
    host_cas_drift,
    missing_agent_config_mounts,
    missing_agent_skill_mounts,
    port_forwards_match,
    worktree_mirror_mount_missing,
)
from agent_circus.msb import MsbInvoker
from agent_circus.msb_sdk import MsbGateway
from agent_circus.sandbox import (
    GuestDiskConfig,
    build_inspect_args,
    parse_inspect_bind_mounts,
    parse_inspect_disk_config,
)

MATCHING_PORTS = frozenset({("127.0.0.1", 8000, 8000, "tcp")})


def make_config(raw: dict) -> object:
    """Parse a raw configuration dictionary."""
    return parse_config(raw)


# --- Port forwards -------------------------------------------------------------


def test_port_forwards_match_accepts_exact_match():
    config = parse_config({"port_forwards": [{"guest_port": 8000, "host_port": 8000}]})
    assert port_forwards_match(config, MATCHING_PORTS) is True


def test_port_forwards_match_rejects_drift():
    config = parse_config({"port_forwards": [{"guest_port": 8000, "host_port": 8000}]})
    assert (
        port_forwards_match(config, frozenset({("127.0.0.1", 9000, 9000, "tcp")}))
        is False
    )


def test_port_forwards_match_ignores_the_router_forward():
    config = parse_config({"port_forwards": [{"guest_port": 8000, "host_port": 8000}]})
    published = MATCHING_PORTS | {("127.0.0.1", 19000, ROUTER_GUEST_PORT, "tcp")}
    assert port_forwards_match(config, published) is True


def test_port_forwards_match_passes_without_configured_forwards():
    config = parse_config({})
    assert port_forwards_match(config, frozenset({("127.0.0.1", 1, 1, "tcp")})) is True


# --- Disks ----------------------------------------------------------------------


def test_disk_drift_problems_empty_when_matching():
    config = parse_config({"msb": {"sandbox": {"docker_disk": "10G"}}})
    guest = GuestDiskConfig(docker_disk_size_mib=10240, mounts_seen=True)
    assert disk_drift_problems(config, "agents-x", guest) == []


def test_disk_drift_problems_reports_smaller_docker_disk():
    config = parse_config({"msb": {"sandbox": {"docker_disk": "20G"}}})
    guest = GuestDiskConfig(docker_disk_size_mib=10240, mounts_seen=True)
    problems = disk_drift_problems(config, "agents-x", guest)
    assert len(problems) == 1
    assert "smaller than" in problems[0]


def test_disk_drift_problems_reports_root_disk_kind():
    config = parse_config({"msb": {"sandbox": {"root_disk": "tmpfs:2G"}}})
    guest = GuestDiskConfig(root_disk_kind="managed", root_disk_size_mib=4096)
    problems = disk_drift_problems(config, "agents-x", guest)
    assert any("root disk kind" in p for p in problems)


def test_disk_drift_problems_reports_persist_volume_mismatch():
    config = parse_config(
        {"msb": {"sandbox": {"docker_disk": "10G", "docker_disk_persist": True}}}
    )
    guest = GuestDiskConfig(
        docker_volume_name="agents-x-docker-wrong", mounts_seen=True
    )
    problems = disk_drift_problems(config, "agents-x", guest)
    assert any("agents-x-docker-wrong" in p for p in problems)


# --- Worktree mirror mount -------------------------------------------------------


def test_worktree_mirror_mount_missing_detects_absent_mount(tmp_path):
    config = parse_config({"git": {"worktree_mirror": True}})
    assert (worktree_mirror_mount_missing(config, tmp_path, [])) is True


def test_worktree_mirror_mount_missing_false_when_mounted(tmp_path):
    config = parse_config({"git": {"worktree_mirror": True}})
    binds = [(str(tmp_path), str(tmp_path))]
    assert (worktree_mirror_mount_missing(config, tmp_path, binds)) is False


def test_worktree_mirror_mount_missing_false_when_disabled(tmp_path):
    config = parse_config({"git": {"worktree_mirror": False}})
    assert worktree_mirror_mount_missing(config, tmp_path, []) is False


# --- Host CAs ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("trust", "answer", "expected"),
    [
        (True, "present", False),
        (True, "absent", True),
        (False, "absent", False),
        (False, "present", True),
    ],
)
def test_host_cas_drift(trust, answer, expected):
    config = parse_config({"msb": {"network": {"trust_host_cas": trust}}})
    assert host_cas_drift(config, answer) is expected


# --- Agent config and skill mounts -------------------------------------------------


def test_missing_agent_config_mounts_reports_missing_guest_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    binds = [(str(home / ".codex"), "/root/.codex")]
    missing = missing_agent_config_mounts(binds, builtin_selection(tmp_path))
    assert missing == ["/root/.claude"]


def test_missing_agent_config_mounts_empty_when_all_mounted(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    binds = [(str(home / ".codex"), "/root/.codex")]
    assert missing_agent_config_mounts(binds, builtin_selection(tmp_path)) == []


def test_missing_agent_skill_mounts_strips_ro_options(tmp_path, monkeypatch):
    home = tmp_path / "home"
    skills = home / ".pi" / "agent" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    config = parse_config({})
    binds = [(str(skills), "/root/.pi/agent/skills")]
    assert missing_agent_skill_mounts(config, binds, builtin_selection(tmp_path)) == []
    assert missing_agent_skill_mounts(config, [], builtin_selection(tmp_path)) == [
        "/root/.pi/agent/skills"
    ]


# --- Caller parity: lifecycle helper and doctor check ------------------------------


INSPECT_MATCHING_PORTS = json.dumps(
    {
        "config": {
            "network": {
                "ports": [
                    {
                        "host_bind": "127.0.0.1",
                        "host_port": 8000,
                        "guest_port": 8000,
                        "protocol": "tcp",
                    }
                ]
            }
        }
    }
)
INSPECT_DRIFTED_PORTS = INSPECT_MATCHING_PORTS.replace(
    '"host_port": 8000', '"host_port": 9000'
)


class FakeInvoker:
    """Invoker double returning a canned inspect document."""

    def __init__(self, inspect_json: str) -> None:
        self.inspect_json = inspect_json

    def run(self, args, **kwargs):
        assert args == build_inspect_args("agents-x")
        return SimpleNamespace(returncode=0, stdout=self.inspect_json, stderr="")


def captured_cli_warnings(call: Callable[[], None]) -> list[logging.LogRecord]:
    """Run *call* and return the warnings logged by ``agent_circus.cli``.

    :param call: Zero-argument callable invoking a lifecycle helper.
    :returns: The warning (or higher) records emitted during the call.
    """
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # ty: ignore[invalid-assignment]
    logger = logging.getLogger("agent_circus.cli")
    logger.addHandler(handler)
    try:
        call()
    finally:
        logger.removeHandler(handler)
    return [r for r in records if r.levelno >= logging.WARNING]


def _lifecycle_port_drift_warns(invoker, config) -> bool:
    """Run the lifecycle port drift helper and return whether it warned."""
    from agent_circus.cli import _warn_on_port_drift

    return bool(
        captured_cli_warnings(
            lambda: _warn_on_port_drift(invoker, config, "agents-x")  # type: ignore[arg-type]
        )
    )


def test_port_rule_agrees_across_both_callers(tmp_path, monkeypatch):
    config_path = tmp_path / ".agent-circus"
    config_path.mkdir()
    (config_path / "config.toml").write_text(
        "[[port_forwards]]\nguest_port = 8000\nhost_port = 8000\n"
    )
    config = parse_config({"port_forwards": [{"guest_port": 8000, "host_port": 8000}]})
    monkeypatch.setattr(
        "agent_circus.config.sandbox_name_for_workspace", lambda _: "agents-x"
    )

    matching = FakeInvoker(INSPECT_MATCHING_PORTS)
    assert port_forwards_match(config, parse_inspect_bind_ports(matching)) is True
    assert _lifecycle_port_drift_warns(matching, config) is False

    drifted = FakeInvoker(INSPECT_DRIFTED_PORTS)
    assert port_forwards_match(config, parse_inspect_bind_ports(drifted)) is False
    assert _lifecycle_port_drift_warns(drifted, config) is True


def parse_inspect_bind_ports(invoker):
    """Helper: fetch and parse the fake invoker's published ports."""
    from agent_circus.sandbox import parse_inspect_ports

    result = invoker.run(build_inspect_args("agents-x"))
    return parse_inspect_ports(result.stdout)


def test_mount_rules_agree_across_both_callers(tmp_path, monkeypatch):
    from agent_circus.cli import _warn_on_mount_drift
    from agent_circus.doctor import check_sandbox_mounts

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = parse_config({"git": {"worktree_mirror": True}})
    binds: list[tuple[str, str]] = []

    # Same inputs, both callers classify as drift.
    assert worktree_mirror_mount_missing(config, tmp_path, binds) is True
    inspect_json = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [{"type": "Bind", "host": "/other", "guest": "/other"}]
                }
            }
        }
    )
    doctor_result = check_sandbox_mounts(
        config, tmp_path, inspect_json, builtin_selection(tmp_path)
    )
    assert doctor_result.status.value == "warn"
    records = captured_cli_warnings(
        lambda: _warn_on_mount_drift(
            cast("MsbInvoker", FakeInvoker(inspect_json)),
            config,
            "agents-x",
            tmp_path,
        )
    )
    assert records

    # Mounted: both callers classify as a match.
    inspect_json = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [
                        {"type": "Bind", "host": str(tmp_path), "guest": str(tmp_path)}
                    ]
                }
            }
        }
    )
    parsed = parse_inspect_bind_mounts(inspect_json)
    assert worktree_mirror_mount_missing(config, tmp_path, parsed) is False
    doctor_result = check_sandbox_mounts(
        config, tmp_path, inspect_json, builtin_selection(tmp_path)
    )
    assert doctor_result.status.value == "pass"


def test_disk_rule_agrees_across_both_callers():
    from agent_circus.cli import _warn_on_disk_drift
    from agent_circus.doctor import check_sandbox_disks

    config = parse_config({"msb": {"sandbox": {"docker_disk": "20G"}}})
    drifted = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [
                        {
                            "type": "Owned",
                            "guest": "/var/lib/docker",
                            "storage": {"kind": "disk", "capacity_mib": 10240},
                        }
                    ]
                }
            }
        }
    )
    guest = parse_inspect_disk_config(drifted)
    assert disk_drift_problems(config, "agents-x", guest)

    invoker = cast("MsbInvoker", FakeInvoker(drifted))
    assert captured_cli_warnings(
        lambda: _warn_on_disk_drift(invoker, config, "agents-x")
    )

    doctor_result = check_sandbox_disks(config, "agents-x", drifted)
    assert doctor_result.status.value == "warn"

    matching = drifted.replace("10240", "20480")
    guest = parse_inspect_disk_config(matching)
    assert disk_drift_problems(config, "agents-x", guest) == []
    invoker = cast("MsbInvoker", FakeInvoker(matching))
    assert (
        captured_cli_warnings(lambda: _warn_on_disk_drift(invoker, config, "agents-x"))
        == []
    )
    doctor_result = check_sandbox_disks(config, "agents-x", matching)
    assert doctor_result.status.value == "pass"


def test_host_cas_rule_agrees_across_both_callers():

    from agent_circus.cli import _guest_exec, _warn_on_trust_host_cas_drift
    from agent_circus.doctor import check_sandbox_host_cas

    config = parse_config({"msb": {"network": {"trust_host_cas": True}}})

    class ProbeInvoker:
        def __init__(self, answer: str) -> None:
            self.answer = answer

        def run(self, args, **kwargs):
            return SimpleNamespace(returncode=0, stdout=self.answer, stderr="")

    class ProbeGateway:
        """Fake gateway whose guest exec answers the host CA probe."""

        def __init__(self, answer: str) -> None:
            self.answer = answer

        async def exec(self, name, command, **kwargs):
            from agent_circus.msb_sdk import ExecOutcome

            return ExecOutcome(exit_code=0, stdout=self.answer, stderr="")

    for answer, drifted in (("absent", True), ("present", False)):
        assert host_cas_drift(config, answer) is drifted
        probe = cast("MsbInvoker", ProbeInvoker(answer))

        def call(probe=probe) -> None:
            guest_exec = _guest_exec("agents-x", probe, CallsGateway(probe.run))
            asyncio.run(
                _warn_on_trust_host_cas_drift(guest_exec, probe, config, "agents-x")
            )

        records = captured_cli_warnings(call)
        assert bool(records) is drifted
        result = asyncio.run(
            check_sandbox_host_cas(
                cast("MsbGateway", ProbeGateway(answer)),
                config,
                "agents-x",
                running=True,
            )
        )
        assert (result.status.value == "warn") is drifted


def test_drift_module_does_not_import_callers():
    """Guard the dependency direction: drift must not import its callers.

    This test only pins the dependency rule that keeps the module
    neutral. It does not prove anything about logging or filesystem
    access.
    """
    import agent_circus.drift as drift_module

    source = Path(drift_module.__file__).read_text(encoding="utf-8")
    assert "from .cli" not in source
    assert "import agent_circus.cli" not in source
    assert "from .doctor" not in source
    assert "import agent_circus.doctor" not in source
