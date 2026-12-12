"""Tests for the harness env in exec, hooks, daemons, and the web shell."""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
import agent_circus.webshell as webshell_module
from agent_circus.cli import app
from agent_circus.config import (
    CONFIG_DIR_NAME,
    CONFIG_FILE_NAME,
    AgentCircusConfig,
    sandbox_name_for_workspace,
)
from agent_circus.harness import SelectedHarness, SelectedHarnesses, with_harness_env
from agent_circus.webshell import shell_launch_for_workspace

runner = CliRunner()

NODE_OPTIONS = "NODE_OPTIONS=--max-old-space-size=4096"


def make_config(env: dict[str, str] | None = None) -> AgentCircusConfig:
    """Return a minimal resolved config with an optional ``[env]`` table.

    :param env: Project env entries.
    :returns: The configuration with the default harness selection.
    """
    return dataclasses.replace(AgentCircusConfig(), env=env or {})


def selection(envs: dict[str, dict[str, str]]) -> SelectedHarnesses:
    """Return a selection of fake harnesses with the given ``[env]`` tables.

    The harnesses are stand-ins; only ``name`` and ``definition.env`` are
    read.

    :param envs: Harness name -> env table.
    :returns: The selection, sorted by name like the real one.
    """
    stand_ins = tuple(
        cast(
            "SelectedHarness",
            SimpleNamespace(name=name, definition=SimpleNamespace(env=env)),
        )
        for name, env in sorted(envs.items())
    )
    return SelectedHarnesses(stand_ins)


def test_with_harness_env_keeps_project_value_on_clash():
    config = make_config({"NODE_OPTIONS": "project"})
    harnesses = selection(
        {"claude-code": {"NODE_OPTIONS": "--max-old-space-size=4096"}}
    )
    merged = with_harness_env(config, harnesses)
    assert merged.env["NODE_OPTIONS"] == "project"
    assert config.env["NODE_OPTIONS"] == "project"  # the input stays unchanged


def test_with_harness_env_adds_harness_values():
    config = make_config({"ONLY_PROJECT": "1"})
    harnesses = selection({"pi": {"PI_HOME": "/opt/pi"}, "codex": {"CODEX": "1"}})
    merged = with_harness_env(config, harnesses)
    assert merged.env == {
        "PI_HOME": "/opt/pi",
        "CODEX": "1",
        "ONLY_PROJECT": "1",
    }


class FakeExecInvoker:
    """Invoker double for the exec boot path (no probes needed)."""

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        if args[0] == "list":
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        if args[0] == "exec" and args[-2:] == ["cat", "/proc/1/comm"]:
            return SimpleNamespace(returncode=0, stdout="init.krun\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def exec_argv(monkeypatch, tmp_path):
    """Patch the CLI so exec boots a sandbox; record the interactive argv.

    The interactive ``msb exec`` runs through ``subprocess.run``; the
    fixture records its argv under ``"last"``.

    :param monkeypatch: Pytest environment patch helper.
    :param tmp_path: Workspace directory.
    :returns: Dict with the last interactive argv.
    """
    recorded: dict = {"last": None}

    def fake_run(argv, **kwargs):
        recorded["last"] = list(argv)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeExecInvoker)
    monkeypatch.setattr(cli_module.subprocess, "run", fake_run)
    return recorded


def test_exec_env_contains_claude_node_options(tmp_path, exec_argv):
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    argv = exec_argv["last"] or []
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
    assert NODE_OPTIONS in envs


def test_exec_env_without_claude_code_has_no_node_options(tmp_path, exec_argv):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b'[harnesses]\nenabled = ["pi"]\n')
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    argv = exec_argv["last"] or []
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
    assert not any(v.startswith("NODE_OPTIONS=") for v in envs)


class FakeHookInvoker:
    """Records invocations; answers ownership and hook-status probes."""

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
                returncode=0,
                stdout=self.behavior["inspect_json"],
                stderr="",
            )
        if args[0] == "exec" and "boot=%s" in args[-1]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def hook_msb(monkeypatch, tmp_path):
    """Patch the CLI for ``hook run`` on a running workspace sandbox."""
    FakeHookInvoker.behavior = {
        "sandbox_name": sandbox_name_for_workspace(tmp_path),
        "inspect_json": json.dumps(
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
        ),
    }
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeHookInvoker)
    return FakeHookInvoker.behavior


def test_hook_env_contains_harness_env(tmp_path, hook_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b'[hooks]\nstartup = "echo s"\n')
    result = runner.invoke(
        app, ["hook", "run", "startup", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    run_args = next(
        c for c in hook_msb["calls"] if c[0] == "exec" and "flock 9" in str(c)
    )
    envs = [run_args[i + 1] for i, a in enumerate(run_args) if a == "--env"]
    assert NODE_OPTIONS in envs


class FakeUpInvoker:
    """Invoker double for ``up`` with daemon registration."""

    calls: ClassVar[list] = []

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        FakeUpInvoker.calls.append(args)
        if args[0] == "list":
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if args[:2] == ["volume", "list"]:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")
        if args[0] == "exec" and args[-2:] == ["cat", "/proc/1/comm"]:
            return SimpleNamespace(returncode=0, stdout="init.krun\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def up_msb(monkeypatch, tmp_path):
    """Patch the CLI invoker for ``up`` and record every call."""
    FakeUpInvoker.calls = []
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeUpInvoker)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    monkeypatch.setattr(cli_module, "SSH_AGENT_PROBE_DELAY", 0)
    return FakeUpInvoker


def test_daemon_env_contains_harness_env(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b"[[daemons]]\n"
        b'name = "web"\n'
        b'command = ["python", "-m", "http.server", "4096"]\n'
        b"port = 4096\n"
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    installs = [
        c
        for c in FakeUpInvoker.calls
        if c[0] == "exec" and any("CIRCUS_DAEMON_ENV_" in a for a in c)
    ]
    assert installs
    envs = [installs[0][i + 1] for i, a in enumerate(installs[0]) if a == "--env"]
    encoded = next(
        v.split("=", 1)[1] for v in envs if v.startswith("CIRCUS_DAEMON_ENV_")
    )
    content = base64.b64decode(encoded).decode()
    assert NODE_OPTIONS in content


def test_webshell_continues_without_harness_env_on_selection_error(
    tmp_path, monkeypatch
):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b"")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    from agent_circus.exceptions import HarnessError

    def failing_selection(config_harnesses, workspace, environ=None):
        raise HarnessError("the harness definition is broken")

    monkeypatch.setattr(webshell_module, "select_harnesses", failing_selection)
    warnings: list[str] = []

    class Handler(logging.Handler):
        def emit(self, record):
            warnings.append(record.getMessage())

    logger = logging.getLogger("agent_circus.webshell")
    handler = Handler()
    logger.addHandler(handler)
    logger.setLevel("WARNING")
    try:
        launch = shell_launch_for_workspace(str(tmp_path))
    finally:
        logger.removeHandler(handler)
    assert any("Harness env is not applied" in w for w in warnings)
    assert "NODE_OPTIONS" not in launch.env
