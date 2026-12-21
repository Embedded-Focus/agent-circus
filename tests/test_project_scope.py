"""Workspace-conflict tests for every workspace-scoped command family.

Every command that derives its sandbox from the workspace must stop on a
workspace conflict before it runs an exec, reads logs, prepares an
environment, or changes guest state. The commands share the resolver, so
the tests are parameterized over the command families and assert, per
family, that the fake invoker records no mutating calls after the
conflict.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.config import sandbox_name_for_workspace

runner = CliRunner()

#: Commands that mutate guest state or run inside the sandbox.
MUTATING_COMMANDS = frozenset({"run", "start", "stop", "remove", "exec", "copy"})


class FakeInvoker:
    """Records invocations; serves a conflicting sandbox for every list."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[0] == "list":
            payload = [{"name": self.behavior["sandbox_name"], "status": "Running"}]
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0, stdout=self.behavior["inspect_json"], stderr=""
            )
        raise AssertionError(f"unexpected call after conflict: {args}")


CONFIG = (
    b'[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 4096\n\n'
    b'[hooks]\nprovision = "echo p"\n'
)


@pytest.fixture
def conflict_msb(tmp_path, monkeypatch):
    """Patch the CLI so the project's sandbox belongs to another workspace."""
    FakeInvoker.behavior = {
        "sandbox_name": sandbox_name_for_workspace(tmp_path),
        "inspect_json": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [
                            {
                                "type": "Bind",
                                "host": "/elsewhere/learning",
                                "guest": "/workspace",
                            }
                        ]
                    }
                }
            }
        ),
    }
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(CONFIG)
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    from conftest import CallsGateway

    monkeypatch.setattr(
        cli_module,
        "create_gateway",
        lambda b: CallsGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior),
    )
    monkeypatch.setattr(cli_module, "DAEMON_READY_TIMEOUT", 0)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    return FakeInvoker.behavior


@pytest.mark.parametrize(
    ("argv", "label"),
    [
        (["logs"], "logs"),
        (["urls"], "urls"),
        (["daemons"], "daemons"),
        (["daemon", "start", "web"], "daemon start"),
        (["daemon", "stop", "web"], "daemon stop"),
        (["daemon", "restart", "web"], "daemon restart"),
        (["daemon", "logs", "web"], "daemon logs"),
        (["hooks"], "hooks"),
        (["hook", "run", "provision"], "hook run"),
        (["hook", "logs", "provision"], "hook logs"),
    ],
)
def test_workspace_commands_stop_on_conflict(tmp_path, conflict_msb, argv, label):
    result = runner.invoke(app, [*argv, "--workspace", str(tmp_path)])
    assert result.exit_code == 1, (label, result.output)
    assert "belongs to workspace" in result.output
    assert "/elsewhere/learning" in result.output
    # Only the read-only discovery calls ran: no exec, no state change.
    assert [c[0] for c in conflict_msb["calls"]] == ["list", "inspect"]


def test_exec_stops_on_conflict(tmp_path, conflict_msb):
    """exec resolves ownership before preparing the environment."""
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    assert [c[0] for c in conflict_msb["calls"]] == ["list", "inspect"]


def test_ps_reports_conflict_instead_of_row(tmp_path, conflict_msb):
    """ps shows a conflict, not a same-named project from elsewhere."""
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
