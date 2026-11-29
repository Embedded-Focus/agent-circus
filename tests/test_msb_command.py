"""Tests for the agent-circus msb command and version --msb-path."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.exceptions import MsbNotFoundError

runner = CliRunner()

FAKE_BINARY = "/fake/msb"


@pytest.fixture
def fake_binary(monkeypatch):
    """Resolve msb to a fake path and record subprocess.run argv.

    :param monkeypatch: Pytest environment patch helper.
    :returns: Dict with the recorded ``argv`` and ``returncode`` to
        simulate.
    """
    recorded: dict = {"argv": None, "returncode": 0}

    def fake_run(argv, **kwargs):
        recorded["argv"] = argv
        return SimpleNamespace(returncode=recorded["returncode"])

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path(FAKE_BINARY))
    monkeypatch.setattr(cli_module.subprocess, "run", fake_run)
    return recorded


def test_msb_command_passes_arguments_unchanged(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "image", "ls", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_binary["argv"] == [FAKE_BINARY, "image", "ls"]


def test_msb_command_passes_help_to_msb(tmp_path, fake_binary):
    result = runner.invoke(app, ["msb", "--help"])
    assert result.exit_code == 0
    assert fake_binary["argv"] == [FAKE_BINARY, "--help"]


def test_msb_command_returns_msb_exit_code(tmp_path, fake_binary):
    fake_binary["returncode"] = 3
    result = runner.invoke(app, ["msb", "logs", "agents-demo"])
    assert result.exit_code == 3


def test_msb_command_reports_missing_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cli_module,
        "resolve_msb_binary",
        lambda b: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    result = runner.invoke(app, ["msb", "image", "ls"])
    assert result.exit_code == 1
    assert "Error:" in result.output


def test_version_msb_path_prints_only_path(tmp_path, fake_binary):
    result = runner.invoke(app, ["version", "--msb-path", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert result.output.strip() == FAKE_BINARY
