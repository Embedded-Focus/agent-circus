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
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition
from typer.testing import CliRunner

import agent_circus.cli as cli_module
import agent_circus.webshell as webshell_module
from agent_circus.cli import app
from agent_circus.config import (
    CONFIG_DIR_NAME,
    CONFIG_FILE_NAME,
    AgentCircusConfig,
    DaemonConfig,
    DataStoreConfig,
    parse_config,
    sandbox_name_for_workspace,
)
from agent_circus.exceptions import HarnessError
from agent_circus.harness import SelectedHarness, SelectedHarnesses, with_harnesses
from agent_circus.webshell import shell_launch_for_workspace

runner = CliRunner()

NODE_OPTIONS = "NODE_OPTIONS=--max-old-space-size=4096"


def make_config(env: dict[str, str] | None = None) -> AgentCircusConfig:
    """Return a minimal resolved config with an optional ``[env]`` table.

    :param env: Project env entries.
    :returns: The configuration with the default harness selection.
    """
    return dataclasses.replace(AgentCircusConfig(), env=env or {})


def selection(
    envs: dict[str, dict[str, str]] | None = None,
    daemons: dict[str, tuple[DaemonConfig, ...]] | None = None,
    data_stores: dict[str, tuple[DataStoreConfig, ...]] | None = None,
) -> SelectedHarnesses:
    """Return a selection of fake harnesses.

    The harnesses are stand-ins; only ``name``, ``definition.env``,
    ``definition.daemons``, and ``definition.data_stores`` are read.

    :param envs: Harness name -> env table.
    :param daemons: Harness name -> daemon tuple.
    :param data_stores: Harness name -> data store tuple.
    :returns: The selection, sorted by name like the real one.
    """
    envs = envs or {}
    daemons = daemons or {}
    data_stores = data_stores or {}
    stand_ins = tuple(
        cast(
            "SelectedHarness",
            SimpleNamespace(
                name=name,
                definition=SimpleNamespace(
                    env=envs.get(name, {}),
                    daemons=daemons.get(name, ()),
                    data_stores=data_stores.get(name, ()),
                ),
            ),
        )
        for name in sorted(set(envs) | set(daemons) | set(data_stores))
    )
    return SelectedHarnesses(stand_ins)


def make_daemon(name: str, **kwargs: Any) -> DaemonConfig:
    """Return a minimal daemon configuration for merge tests.

    :param name: Daemon name.
    :param kwargs: Optional ``DaemonConfig`` field overrides.
    :returns: The daemon configuration.
    """
    defaults: dict[str, Any] = {"command": ("run", name)}
    defaults.update(kwargs)
    return DaemonConfig(name=name, **defaults)


def test_with_harnesses_keeps_project_value_on_clash():
    config = make_config({"NODE_OPTIONS": "project"})
    harnesses = selection(
        {"claude-code": {"NODE_OPTIONS": "--max-old-space-size=4096"}}
    )
    merged = with_harnesses(config, harnesses)
    assert merged.env["NODE_OPTIONS"] == "project"
    assert config.env["NODE_OPTIONS"] == "project"  # the input stays unchanged


def test_with_harnesses_adds_harness_values():
    config = make_config({"ONLY_PROJECT": "1"})
    harnesses = selection({"pi": {"PI_HOME": "/opt/pi"}, "codex": {"CODEX": "1"}})
    merged = with_harnesses(config, harnesses)
    assert merged.env == {
        "PI_HOME": "/opt/pi",
        "CODEX": "1",
        "ONLY_PROJECT": "1",
    }


def test_with_harnesses_orders_project_then_harness_daemons():
    config = dataclasses.replace(
        AgentCircusConfig(),
        daemons=(make_daemon("project-first"), make_daemon("project-second")),
    )
    harnesses = selection(
        daemons={
            "zeta": (make_daemon("zeta-web"),),
            "alpha": (make_daemon("alpha-web"), make_daemon("alpha-api")),
        }
    )
    merged = with_harnesses(config, harnesses)
    assert [daemon.name for daemon in merged.daemons] == [
        "project-first",
        "project-second",
        "alpha-web",
        "alpha-api",
        "zeta-web",
    ]


def test_with_harnesses_is_idempotent():
    config = dataclasses.replace(
        AgentCircusConfig(),
        env={"PROJECT": "1"},
        daemons=(make_daemon("project-web", port=4096),),
    )
    harnesses = selection(
        envs={"alpha": {"HARNESS": "1"}},
        daemons={"alpha": (make_daemon("api", port=4097),)},
    )
    once = with_harnesses(config, harnesses)
    assert with_harnesses(once, harnesses) == once


def test_with_harnesses_project_daemon_replaces_harness_daemon():
    project = make_daemon("web", port=5000, autostart=False)
    config = dataclasses.replace(AgentCircusConfig(), daemons=(project,))
    harnesses = selection(
        daemons={
            "sample": (
                make_daemon("web", port=4096, env={"HARNESS": "1"}),
                make_daemon("other", port=4096),
            )
        }
    )
    merged = with_harnesses(config, harnesses)
    assert merged.daemons == (project, make_daemon("other", port=4096))


def test_with_harnesses_rejects_port_clash_with_harness_daemon():
    config = dataclasses.replace(
        AgentCircusConfig(), daemons=(make_daemon("web", port=4096),)
    )
    harnesses = selection(
        daemons={"sample": (make_daemon("api", port=4096, autostart=False),)}
    )
    with pytest.raises(HarnessError) as excinfo:
        with_harnesses(config, harnesses)
    assert str(excinfo.value) == (
        "Daemon 'web' (project) and daemon 'api' (harness sample) both use port 4096"
    )


def test_with_harnesses_rejects_port_clash_between_harness_daemons():
    harnesses = selection(
        daemons={
            "alpha": (make_daemon("api", port=4096),),
            "beta": (make_daemon("web", port=4096),),
        }
    )
    with pytest.raises(HarnessError) as excinfo:
        with_harnesses(AgentCircusConfig(), harnesses)
    assert str(excinfo.value) == (
        "Daemon 'api' (harness alpha) and daemon 'web' (harness beta) "
        "both use port 4096"
    )


def test_two_project_daemons_on_one_port_still_load():
    config = parse_config(
        {
            "daemons": [
                {"name": "one", "command": ["a"], "port": 4096},
                {"name": "two", "command": ["b"], "port": 4096},
            ]
        }
    )
    merged = with_harnesses(config, selection())
    assert [daemon.name for daemon in merged.daemons] == ["one", "two"]


def make_store(
    name: str, mount_path: str | None = None, size: str = "10G"
) -> DataStoreConfig:
    """Return a data store configuration for merge tests.

    :param name: Store name.
    :param mount_path: Optional guest mount path; defaults to
        ``/var/lib/<name>``.
    :param size: Store size string.
    :returns: The data store configuration.
    """
    return DataStoreConfig(
        name=name,
        mount_path=mount_path or f"/var/lib/{name}",
        size=size,
    )


def test_with_harnesses_orders_project_then_harness_data_stores():
    config = dataclasses.replace(
        AgentCircusConfig(),
        data_stores=(
            make_store("project-first"),
            make_store("project-second"),
        ),
    )
    harnesses = selection(
        data_stores={
            "zeta": (make_store("zeta-home"),),
            "alpha": (make_store("alpha-home"), make_store("alpha-cache")),
        }
    )
    merged = with_harnesses(config, harnesses)
    assert [store.name for store in merged.data_stores] == [
        "project-first",
        "project-second",
        "alpha-home",
        "alpha-cache",
        "zeta-home",
    ]


def test_with_harnesses_project_data_store_replaces_harness_store():
    project = make_store("home", mount_path="/var/lib/project-home", size="20G")
    config = dataclasses.replace(AgentCircusConfig(), data_stores=(project,))
    harnesses = selection(
        data_stores={
            "sample": (
                make_store("home", mount_path="/var/lib/harness-home", size="5G"),
                make_store("other"),
            )
        }
    )
    merged = with_harnesses(config, harnesses)
    assert merged.data_stores == (project, make_store("other"))


def test_with_harnesses_rejects_overlap_with_harness_data_store():
    config = dataclasses.replace(
        AgentCircusConfig(), data_stores=(make_store("project", "/data"),)
    )
    harnesses = selection(data_stores={"alpha": (make_store("harness", "/data/x"),)})
    with pytest.raises(HarnessError) as excinfo:
        with_harnesses(config, harnesses)
    assert str(excinfo.value) == (
        "Data store 'project' (project) and data store 'harness' (harness alpha) "
        "have overlapping mount paths: /data and /data/x"
    )


def test_with_harnesses_rejects_overlap_between_harness_data_stores():
    harnesses = selection(
        data_stores={
            "alpha": (make_store("alpha-store", "/data/a"),),
            "beta": (make_store("beta-store", "/data/a/b"),),
        }
    )
    with pytest.raises(HarnessError) as excinfo:
        with_harnesses(AgentCircusConfig(), harnesses)
    assert str(excinfo.value) == (
        "Data store 'alpha-store' (harness alpha) and data store "
        "'beta-store' (harness beta) have overlapping mount paths: "
        "/data/a and /data/a/b"
    )


def test_with_harnesses_rejects_overlap_between_first_and_third_data_stores():
    config = dataclasses.replace(
        AgentCircusConfig(),
        data_stores=(make_store("first", "/data/a"),),
    )
    harnesses = selection(
        data_stores={
            "alpha": (make_store("middle", "/data/b"),),
            "beta": (make_store("third", "/data/a/x"),),
        }
    )
    with pytest.raises(HarnessError) as excinfo:
        with_harnesses(config, harnesses)
    assert str(excinfo.value) == (
        "Data store 'first' (project) and data store 'third' (harness beta) "
        "have overlapping mount paths: /data/a and /data/a/x"
    )


def test_with_harnesses_replaced_harness_data_store_cannot_cause_overlap():
    config = dataclasses.replace(
        AgentCircusConfig(),
        data_stores=(make_store("home", "/var/lib/project-home"),),
    )
    harnesses = selection(
        data_stores={
            "alpha": (make_store("home", "/data/shared"),),
            "beta": (make_store("beta", "/data/shared/deep"),),
        }
    )
    merged = with_harnesses(config, harnesses)
    assert [store.name for store in merged.data_stores] == ["home", "beta"]


def test_with_harnesses_data_stores_is_idempotent():
    config = dataclasses.replace(
        AgentCircusConfig(), data_stores=(make_store("project-home"),)
    )
    harnesses = selection(data_stores={"alpha": (make_store("alpha-home"),)})
    once = with_harnesses(config, harnesses)
    assert with_harnesses(once, harnesses) == once


def test_up_rejects_harness_data_store_name_clash_without_traceback(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b'[harnesses]\nenabled = ["alpha", "beta"]\n'
    )
    for name in ("alpha", "beta"):
        write_definition(
            config_dir / "harnesses",
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + '[[data_stores]]\nname = "shared"\n'
            + f'mount_path = "/var/lib/{name}"\nsize = "10G"\n',
        )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert (
        "Harnesses alpha and beta both define the data store 'shared'" in result.output
    )
    assert "Traceback" not in result.output


def test_up_rejects_harness_data_store_overlap_without_traceback(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n'
        b'[[data_stores]]\nname = "project"\n'
        b'mount_path = "/data"\nsize = "10G"\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[data_stores]]\nname = "harness"\n'
        + 'mount_path = "/data/x"\nsize = "10G"\n',
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert (
        "Data store 'project' (project) and data store 'harness' (harness "
        "sample) have overlapping mount paths: /data and /data/x" in result.output
    )
    assert "Traceback" not in result.output


def test_up_passes_harness_data_store_to_boot(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[data_stores]]\nname = "sample-home"\n'
        + 'mount_path = "/var/lib/sample"\nsize = "10G"\n',
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    name = sandbox_name_for_workspace(tmp_path)
    assert up_msb.gateway.boot_calls[0]["data_volumes"] == [
        (f"{name}.data.sample-home", "/var/lib/sample", 10240)
    ]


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


def test_daemon_env_does_not_get_harness_setting_values(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n'
        b'[harnesses.sample.settings]\nmodel = "configured-model"\n'
        b'[[daemons]]\nname = "web"\n'
        b'command = ["python", "-m", "http.server", "4096"]\nport = 4096\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[settings.model]\ndescription = "Model name"\n',
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    env = next(
        found
        for found in up_msb.gateway.exec_envs
        if found and any(k.startswith("CIRCUS_DAEMON_ENV_") for k in found)
    )
    encoded = next(
        value for key, value in env.items() if key.startswith("CIRCUS_DAEMON_ENV_")
    )
    content = base64.b64decode(encoded).decode()
    assert "HARNESS_SETTING_MODEL" not in content
    assert "configured-model" not in content


def test_exec_env_does_not_get_harness_setting_values(tmp_path, exec_argv):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n'
        b'[harnesses.sample.settings]\nmodel = "configured-model"\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[settings.model]\ndescription = "Model name"\n',
    )
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    _command, env = exec_argv["last"] or ([], {})
    assert "HARNESS_SETTING_MODEL" not in env
    assert "configured-model" not in env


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


def test_up_rejects_harness_daemon_port_clash_without_traceback(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n'
        b'[[daemons]]\nname = "web"\ncommand = ["a"]\nport = 4096\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[daemons]]\nname = "api"\ncommand = ["b"]\nport = 4096\n',
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert (
        "Daemon 'web' (project) and daemon 'api' (harness sample) both use port 4096"
        in result.output
    )
    assert "Traceback" not in result.output


def test_up_registers_harness_daemon_and_router_route(tmp_path, up_msb):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[daemons]]\nname = "hweb"\n'
        + 'command = ["python", "-m", "http.server", "4097"]\nport = 4097\n',
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    gateway = up_msb.gateway
    daemon_indexes = [
        i
        for i, env in enumerate(gateway.exec_envs)
        if env and "CIRCUS_DAEMON_ENV_HWEB" in env
    ]
    assert daemon_indexes
    install_command = gateway.exec_calls[daemon_indexes[0]]
    assert "# daemon hweb" in install_command[-1]
    router_scripts = [
        command[-1]
        for command in gateway.exec_calls
        if command[:2] == ["sh", "-c"] and "/run/circus-router" in command[-1]
    ]
    assert any('{"hweb": 4097}' in script for script in router_scripts)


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


def test_webshell_continues_without_harness_env_on_merge_error(tmp_path, monkeypatch):
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir()
    (config_dir / CONFIG_FILE_NAME).write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n'
        b'[[daemons]]\nname = "web"\ncommand = ["a"]\nport = 4096\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[daemons]]\nname = "api"\ncommand = ["b"]\nport = 4096\n',
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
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
    assert any(
        "Harness env is not applied" in w and "both use port 4096" in w
        for w in warnings
    )
    assert launch.workdir
