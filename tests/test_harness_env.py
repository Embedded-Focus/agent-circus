"""Tests for the harness env in exec, hooks, daemons, and the web shell."""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest
from conftest import CallsGateway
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
    """Patch the CLI so exec runs through the gateway; record the command.

    The interactive exec runs through the SDK gateway (attach on a
    TTY, a piped stream otherwise); the fixture records the command
    list and its env overrides under ``"last"``.

    :param monkeypatch: Pytest environment patch helper.
    :param tmp_path: Workspace directory.
    :returns: Dict with the last recorded ``(command, env)`` pair.
    """
    recorded: dict = {"last": None}

    class RecordingGateway(CallsGateway):
        async def attach(self, name, command, **kwargs) -> int:
            recorded["last"] = (list(command), dict(kwargs.get("env") or {}))
            return 0

        async def exec_piped(self, name, command, **kwargs) -> int:
            recorded["last"] = (list(command), dict(kwargs.get("env") or {}))
            return 0

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeExecInvoker)
    monkeypatch.setattr(
        cli_module,
        "create_gateway",
        lambda b: RecordingGateway(FakeExecInvoker(Path("/fake")).run),
    )
    return recorded


def test_exec_env_contains_claude_node_options(tmp_path, exec_argv):
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    _command, env = exec_argv["last"] or ([], {})
    assert env.get("NODE_OPTIONS") == "--max-old-space-size=4096"


def test_exec_env_without_claude_code_has_no_node_options(tmp_path, exec_argv):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b'[harnesses]\nenabled = ["pi"]\n')
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    _command, env = exec_argv["last"] or ([], {})
    assert "NODE_OPTIONS" not in env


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
    FakeHookInvoker.behavior["gateway"] = CallsGateway(
        FakeHookInvoker(Path("/fake")).run, FakeHookInvoker.behavior
    )
    monkeypatch.setattr(
        cli_module, "create_gateway", lambda b: FakeHookInvoker.behavior["gateway"]
    )
    return FakeHookInvoker.behavior


def test_hook_env_contains_harness_env(tmp_path, hook_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b'[hooks]\nstartup = "echo s"\n')
    result = runner.invoke(
        app, ["hook", "run", "startup", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    gateway = hook_msb["gateway"]
    pairs = list(zip(gateway.exec_calls, gateway.exec_envs))
    _command, env = next((c, e) for c, e in pairs if e and "CIRCUS_HOOK_B64" in e)
    assert env.get("NODE_OPTIONS") == "--max-old-space-size=4096"


class FakeUpInvoker:
    """Invoker double for ``up`` with daemon registration."""

    calls: ClassVar[list] = []
    #: Inspect document the fake serves (the workspace's own project).
    inspect_json: ClassVar[str] = "{}"
    #: The gateway the fixture patched into the CLI.
    gateway: ClassVar[Any] = None

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        FakeUpInvoker.calls.append(args)
        if args[0] == "list":
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if args[:2] == ["volume", "list"]:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0, stdout=FakeUpInvoker.inspect_json, stderr=""
            )
        if args[0] == "exec" and args[-2:] == ["cat", "/proc/1/comm"]:
            return SimpleNamespace(returncode=0, stdout="init.krun\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def up_msb(monkeypatch, tmp_path):
    """Patch the CLI invoker for ``up`` and record every call."""
    FakeUpInvoker.calls = []
    FakeUpInvoker.inspect_json = json.dumps(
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
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeUpInvoker)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    monkeypatch.setattr(cli_module, "SSH_AGENT_PROBE_DELAY", 0)
    gateway = CallsGateway(FakeUpInvoker(Path("/fake")).run)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    FakeUpInvoker.gateway = gateway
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
    gateway = up_msb.gateway
    _index, env = next(
        (i, e)
        for i, e in enumerate(gateway.exec_envs)
        if e and any(k.startswith("CIRCUS_DAEMON_ENV_") for k in e)
    )
    encoded = next(
        value for key, value in env.items() if key.startswith("CIRCUS_DAEMON_ENV_")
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
