"""Tests for the agent-circus daemon commands: daemons, daemon start/stop/restart/logs."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import CallsGateway
from harness_helpers import MINIMAL_HARNESS_TOML, capture_cli_warnings, write_definition
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import _format_columns, app
from agent_circus.config import sandbox_name_for_workspace

runner = CliRunner()


def write_harness_daemon(tmp_path: Path, daemons_toml: str) -> None:
    """Write an enabled project harness with the given daemon tables.

    :param tmp_path: Workspace directory.
    :param daemons_toml: TOML text appended to the harness definition.
    """
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample") + daemons_toml,
    )


def write_broken_harness_with_project_daemon(tmp_path: Path) -> None:
    """Write a project daemon and a broken enabled harness definition.

    :param tmp_path: Workspace directory.
    """
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n'
        b'[[daemons]]\nname = "web"\n'
        b'command = ["python", "-m", "http.server", "4096"]\nport = 4096\n'
    )
    write_definition(config_dir / "harnesses", "sample", "name = ")


class FakeInvoker:
    """Records invocations; scripted per-subcommand behavior for daemons."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[0] == "list":
            name = self.behavior.get("sandbox_name")
            running = self.behavior.get("running", True)
            payload = [{"name": name, "status": "Running"}] if running else []
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("inspect_json", ""),
                stderr="",
            )
        if args[0] == "exec" and "s6-svstat" in args[-1]:
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("status_stdout", ""),
                stderr="",
            )
        if args[0] == "exec":
            return SimpleNamespace(
                returncode=self.behavior.get("exec_rc", 0), stdout="", stderr=""
            )
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def fake_msb(tmp_path, monkeypatch):
    """Patch the CLI invoker; provide a workspace config with two daemons."""
    FakeInvoker.behavior = {}
    FakeInvoker.behavior["sandbox_name"] = sandbox_name_for_workspace(tmp_path)
    FakeInvoker.behavior["inspect_json"] = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [
                        {"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}
                    ]
                }
            }
        }
    )
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[daemons]]\n"
        b'name = "web"\n'
        b'command = ["python", "-m", "http.server", "4096"]\n'
        b"port = 4096\n\n"
        b"[[daemons]]\n"
        b'name = "db"\n'
        b'command = ["sleep", "infinity"]\n'
        b"autostart = false\n\n"
        b"[[port_forwards]]\n"
        b"container_port = 4096\n"
        b"host_port = 14096\n"
    )
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(cli_module, "DAEMON_READY_TIMEOUT", 0)
    fake_gateway = CallsGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: fake_gateway)
    FakeInvoker.behavior["gateway"] = fake_gateway
    return FakeInvoker.behavior


def test_format_columns_pads_all_but_last_column():
    assert _format_columns([["A", "BB"], ["CCC", "D"]]) == "A    BB\nCCC  D"


def test_daemons_lists_configured_and_registered_daemons(tmp_path, fake_msb):
    fake_msb["status_stdout"] = "web 0 true true 2230 45\n"
    result = runner.invoke(app, ["daemons", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "NAME" in result.output
    assert "STATE" in result.output
    lines = {line.split()[0]: line for line in result.output.splitlines()[1:] if line}
    assert "running" in lines["web"]
    assert "2230" in lines["web"]
    assert "45s" in lines["web"]
    assert "4096" in lines["web"]
    # Exposed daemons show the central proxy URL, not the direct forward.
    assert "http://127.0.0.1:14096" not in lines["web"]
    assert (
        f"http://web.{sandbox_name_for_workspace(tmp_path)}.localhost:7700/"
        in lines["web"]
    )
    assert "not registered" in lines["db"]


def test_daemons_shows_unconfigured_service_as_not_in_config(tmp_path, fake_msb):
    fake_msb["status_stdout"] = "web 0 true true 2230 45\nold 0 false false -1 5\n"
    result = runner.invoke(app, ["daemons", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "stopped (not in config)" in result.output


def test_daemons_fails_when_sandbox_is_not_running(tmp_path, fake_msb):
    fake_msb["running"] = False
    result = runner.invoke(app, ["daemons", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "agent-circus up" in result.output


def test_daemon_start_runs_start_script_and_prints_url(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["daemon", "start", "web", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert "✓ Started daemon web" in result.output
    execs = [c for c in fake_msb["calls"] if c[0] == "exec"]
    assert any("s6-svc -u" in c[-1] for c in execs)


def test_daemon_stop_fails_for_unknown_daemon(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["daemon", "stop", "nope", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert "no daemon named 'nope'" in result.output
    assert "harness" in result.output
    assert "configured: web, db" in result.output


def test_daemon_stop_fails_when_daemon_is_not_registered(tmp_path, fake_msb):
    fake_msb["exec_rc"] = 4
    result = runner.invoke(app, ["daemon", "stop", "web", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "not registered" in result.output


def test_daemon_logs_runs_tail_command(tmp_path, fake_msb):
    result = runner.invoke(
        app,
        ["daemon", "logs", "web", "-n", "20", "-f", "--workspace", str(tmp_path)],
    )
    assert result.exit_code == 0
    execs = [c for c in fake_msb["calls"] if c[0] == "exec"]
    assert execs[-1][-5:] == [
        "tail",
        "-n",
        "20",
        "-F",
        "/var/log/circus-daemons/web/current",
    ]


def test_daemons_lists_harness_daemon(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_harness_daemon(
        tmp_path,
        '[[daemons]]\nname = "hweb"\n'
        'command = ["python", "-m", "http.server", "4096"]\nport = 4096\n',
    )
    fake_msb["status_stdout"] = "hweb 0 true true 2230 45\n"
    result = runner.invoke(app, ["daemons", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    lines = {line.split()[0]: line for line in result.output.splitlines()[1:] if line}
    assert "hweb" in lines
    assert "running" in lines["hweb"]
    assert "(not in config)" not in lines["hweb"]
    assert "4096" in lines["hweb"]


def test_daemons_without_any_daemon_mentions_harnesses(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    (config_dir / "config.toml").write_bytes(b"")
    result = runner.invoke(app, ["daemons", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert (
        "No daemons configured. Add them under [[daemons]] in "
        ".agent-circus/config.toml, or enable a harness that brings one."
    ) in result.output


def test_daemons_warns_for_broken_harness_and_lists_project_daemon(tmp_path, fake_msb):
    write_broken_harness_with_project_daemon(tmp_path)
    fake_msb["status_stdout"] = "web 0 true true 2230 45\n"
    with capture_cli_warnings() as warnings:
        result = runner.invoke(app, ["daemons", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "web" in result.output
    assert any("Harness daemons are not included" in message for message in warnings)


def test_daemon_stop_stops_harness_daemon(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_harness_daemon(
        tmp_path,
        '[[daemons]]\nname = "hweb"\ncommand = ["sleep", "1"]\n',
    )
    result = runner.invoke(
        app, ["daemon", "stop", "hweb", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert "Stopped daemon hweb" in result.output
    execs = [c for c in fake_msb["calls"] if c[0] == "exec"]
    assert any("circus-daemon-hweb" in c[-1] and "s6-svc -wD" in c[-1] for c in execs)


def test_daemon_stop_warns_for_broken_harness_and_stops_project_daemon(
    tmp_path, fake_msb
):
    write_broken_harness_with_project_daemon(tmp_path)
    with capture_cli_warnings() as warnings:
        result = runner.invoke(
            app, ["daemon", "stop", "web", "--workspace", str(tmp_path)]
        )
    assert result.exit_code == 0
    assert "Stopped daemon web" in result.output
    assert any("Harness daemons are not included" in message for message in warnings)


def test_daemon_logs_shows_harness_daemon_logs(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_harness_daemon(
        tmp_path,
        '[[daemons]]\nname = "hweb"\ncommand = ["sleep", "1"]\n',
    )
    result = runner.invoke(
        app, ["daemon", "logs", "hweb", "-n", "20", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    execs = [c for c in fake_msb["calls"] if c[0] == "exec"]
    assert execs[-1][-4:] == [
        "tail",
        "-n",
        "20",
        "/var/log/circus-daemons/hweb/current",
    ]


def test_daemon_logs_warns_for_broken_harness_and_logs_project_daemon(
    tmp_path, fake_msb
):
    write_broken_harness_with_project_daemon(tmp_path)
    with capture_cli_warnings() as warnings:
        result = runner.invoke(
            app, ["daemon", "logs", "web", "-n", "20", "--workspace", str(tmp_path)]
        )
    assert result.exit_code == 0
    assert any("Harness daemons are not included" in message for message in warnings)
    execs = [c for c in fake_msb["calls"] if c[0] == "exec"]
    assert execs[-1][-4:] == [
        "tail",
        "-n",
        "20",
        "/var/log/circus-daemons/web/current",
    ]
