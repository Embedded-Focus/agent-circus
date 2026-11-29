"""Tests for the agent-circus msb command and version --msb-path."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.exceptions import MsbNotFoundError

runner = CliRunner()

FAKE_BINARY = "/fake/msb"


class ExecCalled(Exception):
    """Raised by the os.execv fake; stores the exec call."""

    def __init__(self, path: str, argv: list[str]) -> None:
        super().__init__(path)
        self.path = path
        self.argv = argv


@pytest.fixture
def fake_binary(monkeypatch):
    """Resolve msb to a fake path and record os.execv calls.

    :param monkeypatch: Pytest environment patch helper.
    :returns: Dict with the ``call`` (an ``ExecCalled``) to record and
        an optional ``exec_error`` to raise instead.
    """
    recorded: dict = {"call": None, "exec_error": None}

    def fake_execv(path, argv):
        if recorded["exec_error"] is not None:
            raise recorded["exec_error"]
        raise ExecCalled(path, argv)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path(FAKE_BINARY))
    monkeypatch.setattr(cli_module.os, "execv", fake_execv)
    return recorded


def test_msb_command_passes_arguments_unchanged(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "--workspace", str(tmp_path), "image", "ls"])
    assert isinstance(result.exception, ExecCalled)
    assert str(result.exception.path) == FAKE_BINARY
    assert result.exception.argv == [FAKE_BINARY, "image", "ls"]


def test_msb_command_passes_help_to_msb(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "--help"])
    assert isinstance(result.exception, ExecCalled)
    assert result.exception.argv == [FAKE_BINARY, "--help"]


def test_msb_command_passes_options_after_msb_arguments(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "exec", "-w", "/work", "agents-demo"])
    assert isinstance(result.exception, ExecCalled)
    assert result.exception.argv == [FAKE_BINARY, "exec", "-w", "/work", "agents-demo"]


def test_msb_command_keeps_double_dash_after_msb_arguments(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "exec", "agents-demo", "--", "ls", "-la"])
    assert isinstance(result.exception, ExecCalled)
    assert result.exception.argv == [
        FAKE_BINARY,
        "exec",
        "agents-demo",
        "--",
        "ls",
        "-la",
    ]


def test_msb_command_reads_workspace_before_msb_arguments(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "--workspace", str(tmp_path), "image", "ls"])
    assert isinstance(result.exception, ExecCalled)
    assert result.exception.argv == [FAKE_BINARY, "image", "ls"]


def test_msb_command_reports_exec_failure(tmp_path, fake_binary):
    fake_binary["exec_error"] = OSError(13, "Permission denied")
    result = runner.invoke(app, ["msb", "image", "ls"])
    assert result.exit_code == 1
    assert "Error: cannot run" in result.output
    assert "Permission denied" in result.output


def test_msb_command_reports_missing_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cli_module,
        "resolve_msb_binary",
        lambda b: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    result = runner.invoke(app, ["msb", "image", "ls"])
    assert result.exit_code == 1
    assert "Error:" in result.output


def test_msb_command_runs_with_invalid_config(tmp_path, fake_binary, monkeypatch):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text("this is not toml")
    recorded: dict = {"arg": "unset"}

    def recording_resolve(binary):
        recorded["arg"] = binary
        return Path(FAKE_BINARY)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", recording_resolve)
    result = runner.invoke(app, ["msb", "--workspace", str(tmp_path), "image", "ls"])
    assert isinstance(result.exception, ExecCalled)
    assert result.exception.argv == [FAKE_BINARY, "image", "ls"]
    # A broken [msb] binary setting must not be used.
    assert recorded["arg"] is None
    assert "Ignoring the agent-circus configuration" in result.output


def test_msb_command_uses_configured_binary_with_valid_config(
    tmp_path, fake_binary, monkeypatch
):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text('[msb]\nbinary = "/opt/msb"\n')
    recorded: dict = {"arg": "unset"}

    def recording_resolve(binary):
        recorded["arg"] = binary
        return Path(FAKE_BINARY)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", recording_resolve)
    result = runner.invoke(app, ["msb", "--workspace", str(tmp_path), "image", "ls"])
    assert isinstance(result.exception, ExecCalled)
    assert recorded["arg"] == "/opt/msb"


def test_version_msb_path_prints_only_path(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path(FAKE_BINARY))
    result = runner.invoke(app, ["version", "--msb-path", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert result.output.strip() == FAKE_BINARY
