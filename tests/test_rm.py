"""Tests for the agent-circus remove (rm) command."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import CallsGateway
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.config import sandbox_name_for_workspace
from agent_circus.exceptions import MsbCommandError

runner = CliRunner()


def inspect_output(tmp_path: Path) -> str:
    """Build an inspect payload with the workspace project-root mount."""
    return json.dumps(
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


class FakeInvoker:
    """Records invocations and replays canned stdout/stderr or failures."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[:2] == ["volume", "list"]:
            return SimpleNamespace(
                returncode=0, stdout=self.behavior.get("volume_list", "[]"), stderr=""
            )
        if args[0] == "inspect":
            outputs = self.behavior.get("inspect_outputs")
            stdout = (
                outputs.get(args[1], "")
                if outputs is not None
                else self.behavior.get("inspect_json", "")
            )
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        if args[0] == "exec" and args[-2:] == ["cat", "/proc/1/comm"]:
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("pid1", "init.krun\n"),
                stderr="",
            )
        if self.behavior.get("fail_for") and any(
            fail in args for fail in self.behavior["fail_for"]
        ):
            raise MsbCommandError(
                f"msb failed: {self.behavior.get('stderr', '')}",
                returncode=self.behavior.get("fail_code", 1),
                stderr=self.behavior.get("stderr", ""),
            )
        stdout = self.behavior.get("stdout", "[]")
        if args[0] == "list":
            list_outputs = self.behavior.get("list_outputs")
            if list_outputs:
                if len(list_outputs) > 1:
                    stdout = list_outputs.pop(0)
                else:
                    stdout = list_outputs[0]
            if "--running" in args:
                # Like msb: --running lists only the running sandboxes.
                entries = json.loads(stdout)
                stdout = json.dumps(
                    [e for e in entries if e.get("status") == "Running"]
                )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def list_output(*names: str) -> str:
    """Build an msb list payload for the given sandbox names."""
    return json.dumps([{"name": name, "status": "Stopped"} for name in names])


@pytest.fixture
def fake_msb(monkeypatch):
    """Patch the CLI to use a FakeInvoker with per-test behavior."""
    FakeInvoker.behavior = {}
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    fake_gateway = CallsGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: fake_gateway)
    FakeInvoker.behavior["gateway"] = fake_gateway
    return FakeInvoker.behavior


def existing_workspace_project(behavior: dict, tmp_path: Path) -> str:
    """Make the fake msb report the workspace's own project sandbox."""
    name = sandbox_name_for_workspace(tmp_path)
    behavior["stdout"] = list_output(name)
    behavior["inspect_json"] = inspect_output(tmp_path)
    return name


def test_remove_defaults_to_workspace_project(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["calls"] == [
        ["list", "--format", "json"],
        ["inspect", name, "--format", "json"],
        ["volume", "list", "--format", "json"],
        ["inspect", name, "--format", "json"],
        ["list", "--format", "json"],
        ["remove", "--force", name],
    ]
    project = name.removeprefix("agents-")
    assert f"✓ Removed project {project}" in result.output
    assert name not in result.output


def test_remove_removes_through_the_gateway(tmp_path, fake_msb):
    """The removal goes through gateway.remove(force=True)."""
    name = existing_workspace_project(fake_msb, tmp_path)

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    gateway = fake_msb["gateway"]
    assert gateway.remove_calls == [(name, {"force": True})]
    # The removal argv the gateway fake replayed is the only one.
    assert [c for c in fake_msb["calls"] if c[0] == "remove"] == [
        ["remove", "--force", name]
    ]


def test_remove_explicit_project_names_are_host_wide(tmp_path, fake_msb):
    """Named removal works from a workspace that owns nothing itself."""
    fake_msb["stdout"] = list_output("agents-alpha", "agents-beta")
    fake_msb["inspect_outputs"] = {
        "agents-alpha": inspect_output(Path("/somewhere/alpha")),
        "agents-beta": inspect_output(Path("/elsewhere/beta")),
    }
    result = runner.invoke(
        app,
        ["remove", "-f", "--workspace", str(tmp_path), "alpha", "beta"],
    )
    assert result.exit_code == 0
    assert ["remove", "--force", "agents-alpha"] in fake_msb["calls"]
    assert ["remove", "--force", "agents-beta"] in fake_msb["calls"]
    # The named targets were not checked against the current workspace.
    assert "✓ Removed project alpha" in result.output
    assert "✓ Removed project beta" in result.output


def test_remove_rejects_internal_sandbox_name(tmp_path, fake_msb):
    """The agents- prefix is reserved: internal names are not project names."""
    result = runner.invoke(
        app, ["rm", "-f", "--workspace", str(tmp_path), "agents-stempelwerk"]
    )
    assert result.exit_code == 1
    assert "reserved" in result.output
    assert "remove" not in [
        args[0] for args in fake_msb.get("calls", []) if args
    ] or not any(args[0] == "remove" for args in fake_msb.get("calls", []))


def test_remove_rejects_unknown_project_name(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["rm", "-f", "--workspace", str(tmp_path), "no-such-project"]
    )
    assert result.exit_code == 1
    assert "No agent-circus project named" in result.output


def test_remove_rejects_prefixed_vm_that_is_not_a_project(tmp_path, fake_msb):
    """A valid-name sandbox without a project-root mount is rejected."""
    fake_msb["stdout"] = list_output("agents-orphan")
    fake_msb["inspect_json"] = json.dumps({"config": {"spec": {"mounts": []}}})
    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path), "orphan"])
    assert result.exit_code == 1
    assert "not a valid agent-circus project" in result.output


def test_remove_without_force_uses_no_msb_force_flag(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["remove", "--workspace", str(tmp_path)], input="y\n")
    assert result.exit_code == 0
    assert ["remove", name] in fake_msb["calls"]
    assert ["remove", "--force", name] not in fake_msb["calls"]


def test_remove_without_force_shows_project_and_recorded_workspace(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["rm", "--workspace", str(tmp_path)], input="y\n")
    assert result.exit_code == 0
    project = sandbox_name_for_workspace(tmp_path).removeprefix("agents-")
    assert f"{project} (workspace: {tmp_path})" in result.output


def test_remove_without_force_prompts_and_aborts_on_no(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["rm", "--workspace", str(tmp_path)], input="n\n")
    assert result.exit_code == 0
    assert "Aborted." in result.output
    # Only the discovery calls ran before the prompt; no msb removal
    # happened.
    assert not [args for args in fake_msb["calls"] if args[0] == "remove"]


def test_remove_without_name_stops_on_workspace_conflict(tmp_path, fake_msb):
    """An unnamed removal refuses a project owned by another workspace."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_json"] = inspect_output(Path("/elsewhere/learning"))
    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    # No volume listing and no removal: the conflict stops first.
    assert [args[0] for args in fake_msb["calls"]] == ["list", "inspect"]


def test_remove_failure_exits_nonzero(tmp_path, fake_msb):
    fake_msb["stdout"] = list_output("agents-doomed")
    fake_msb["inspect_json"] = inspect_output(Path("/somewhere/doomed"))
    fake_msb["fail_for"] = ["agents-doomed"]
    fake_msb["stderr"] = "error: sandbox agents-doomed is running"
    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path), "doomed"])
    assert result.exit_code == 1
    assert "Error:" in result.output


def test_remove_keeps_docker_volume_by_default(tmp_path, fake_msb):
    fake_msb["volume_list"] = json.dumps(
        [{"name": "agents-a-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )
    fake_msb["stdout"] = list_output("agents-a")
    fake_msb["inspect_outputs"] = {"agents-a": inspect_output(Path("/somewhere/a"))}
    result = runner.invoke(app, ["remove", "-f", "a", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Kept docker volume agents-a-docker" in result.output


def test_remove_volumes_deletes_docker_volume(tmp_path, fake_msb):
    fake_msb["volume_list"] = json.dumps(
        [{"name": "agents-a-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )
    fake_msb["stdout"] = list_output("agents-a")
    fake_msb["inspect_outputs"] = {"agents-a": inspect_output(Path("/somewhere/a"))}
    result = runner.invoke(
        app, ["remove", "-f", "--volumes", "a", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert ["volume", "remove", "agents-a-docker"] in fake_msb["calls"]


def test_remove_volume_failure_exits_nonzero(tmp_path, fake_msb):
    fake_msb["volume_list"] = json.dumps(
        [{"name": "agents-a-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )
    fake_msb["stdout"] = list_output("agents-a")
    fake_msb["inspect_outputs"] = {"agents-a": inspect_output(Path("/somewhere/a"))}
    fake_msb["fail_for"] = ["agents-a-docker"]
    result = runner.invoke(
        app, ["remove", "-f", "--volumes", "a", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert "could not delete docker volume" in result.output


def test_remove_failure_shows_remediation_hint(tmp_path, monkeypatch):
    """A gateway failure carrying the raw msb stderr keeps the hint."""
    fake = tmp_path / "msb"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "list" ]; then\n'
        '  echo \'[{"name": "agents-doomed", "status": "Stopped"}]\'\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "inspect" ]; then\n'
        '  echo \'{"config": {"spec": {"mounts": [{"type": "Bind", '
        '"host": "/somewhere/doomed", "guest": "/workspace"}]}}}\'\n'
        "  exit 0\n"
        "fi\n"
        "echo 'error: sandbox agents-doomed is running' >&2\n"
        "exit 1\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: fake)
    monkeypatch.setattr(cli_module, "check_version", lambda binary: None)

    class FailingGateway:
        async def list_sandboxes(self, *, running_only: bool = False):
            from agent_circus.sandbox import parse_sandbox_list_output

            return parse_sandbox_list_output(list_output("agents-doomed"))

        async def list_volumes(self):
            return []

        async def saved_config(self, name: str) -> str:
            return inspect_output(Path("/somewhere/doomed"))

        async def remove(self, name: str, *, force: bool = False) -> None:
            raise MsbCommandError(
                "msb remove --force failed with exit code 1: error: sandbox "
                "agents-doomed is running",
                returncode=1,
                stderr="error: sandbox agents-doomed is running",
            )

    monkeypatch.setattr(cli_module, "create_gateway", lambda b: FailingGateway())
    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path), "doomed"])
    assert result.exit_code == 1
    assert "is running" in result.output
    assert "--force" in result.output  # remediation hint is shown


def test_rm_is_hidden_alias_of_remove(tmp_path, fake_msb):
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "rm" not in result.output
    assert "remove" in result.output


def running_list_output(running: list[str], stopped: list[str]) -> str:
    """Build an msb list payload with running and stopped sandboxes."""
    return json.dumps(
        [{"name": name, "status": "Running"} for name in running]
        + [{"name": name, "status": "Stopped"} for name in stopped]
    )


def test_remove_without_force_refuses_running_project_with_hint(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = running_list_output([name], [])
    fake_msb["inspect_json"] = inspect_output(tmp_path)
    result = runner.invoke(app, ["rm", "--workspace", str(tmp_path)], input="y\n")
    assert result.exit_code == 1
    project = name.removeprefix("agents-")
    assert f"Project {project} is running" in result.output
    assert "agent-circus rm -f" in result.output
    # The check runs before the prompt, and nothing is removed.
    assert "Are you sure" not in result.output
    assert not [args for args in fake_msb["calls"] if args[0] == "remove"]


def test_remove_without_force_removes_nothing_when_one_named_project_runs(
    tmp_path, fake_msb
):
    fake_msb["stdout"] = running_list_output(["agents-beta"], ["agents-alpha"])
    fake_msb["inspect_outputs"] = {
        "agents-alpha": inspect_output(Path("/somewhere/alpha")),
        "agents-beta": inspect_output(Path("/elsewhere/beta")),
    }
    result = runner.invoke(
        app, ["rm", "--workspace", str(tmp_path), "alpha", "beta"], input="y\n"
    )
    assert result.exit_code == 1
    assert "Project beta is running" in result.output
    assert not [args for args in fake_msb["calls"] if args[0] == "remove"]


def test_remove_with_force_skips_the_running_check(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = running_list_output([name], [])
    fake_msb["inspect_json"] = inspect_output(tmp_path)
    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["remove", "--force", name] in fake_msb["calls"]
    assert ["list", "--running", "--format", "json"] not in fake_msb["calls"]


def test_remove_force_stops_running_s6_sandbox_before_removal(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    running = running_list_output([name], [])
    stopped = running_list_output([], [name])
    fake_msb["stdout"] = running
    fake_msb["inspect_json"] = inspect_output(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [running, running, stopped]

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    stop_all = [
        i
        for i, c in enumerate(calls)
        if c[0] == "exec" and "s6-svc -wD" in c[-1] and "kill -TERM 1" not in c[-1]
    ]
    sync = [i for i, c in enumerate(calls) if c[0] == "exec" and c[-1:] == ["sync"]]
    kill = [i for i, c in enumerate(calls) if c[-3:] == ["sh", "-c", "kill -TERM 1"]]
    remove = [i for i, c in enumerate(calls) if c == ["remove", "--force", name]]
    assert stop_all and sync and kill and remove
    assert stop_all[0] < sync[0] < kill[0] < remove[0]


def test_remove_force_runs_no_guest_stop_for_stopped_sandbox(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert ["remove", "--force", name] in calls
    assert not [c for c in calls if c[0] in ("exec", "stop")]


def test_remove_force_stops_only_running_of_two_projects(tmp_path, fake_msb):
    running = "agents-running"
    stopped = "agents-stopped"
    combined = running_list_output([running], [stopped])
    both_stopped = running_list_output([], [running, stopped])
    fake_msb["stdout"] = combined
    fake_msb["inspect_outputs"] = {
        running: inspect_output(Path("/somewhere/running")),
        stopped: inspect_output(Path("/elsewhere/stopped")),
    }
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [combined, combined, combined, both_stopped]

    result = runner.invoke(
        app,
        ["rm", "-f", "--workspace", str(tmp_path), "running", "stopped"],
    )

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert ["remove", "--force", running] in calls
    assert ["remove", "--force", stopped] in calls
    stop_all = [
        c
        for c in calls
        if c[0] == "exec" and "s6-svc -wD" in c[-1] and "kill -TERM 1" not in c[-1]
    ]
    sync = [c for c in calls if c[0] == "exec" and c[-1:] == ["sync"]]
    kill = [c for c in calls if c[-3:] == ["sh", "-c", "kill -TERM 1"]]
    assert len(stop_all) == 1
    assert len(sync) == 1
    assert len(kill) == 1
    assert calls.index(stop_all[0]) < calls.index(["remove", "--force", running])
    assert calls.index(stop_all[0]) < calls.index(["remove", "--force", stopped])


def test_remove_force_plain_stops_running_sandbox_without_s6(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = running_list_output([name], [])
    fake_msb["inspect_json"] = inspect_output(tmp_path)

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert ["stop", name] in calls
    assert ["remove", "--force", name] in calls
    assert calls.index(["stop", name]) < calls.index(["remove", "--force", name])
    assert not any(c[-3:] == ["sh", "-c", "kill -TERM 1"] for c in calls)


def test_remove_force_runs_s6_steps_with_init_none_in_config(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[msb.sandbox]\ninit = "none"\n')
    name = sandbox_name_for_workspace(tmp_path)
    running = running_list_output([name], [])
    stopped = running_list_output([], [name])
    fake_msb["stdout"] = running
    fake_msb["inspect_json"] = inspect_output(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [running, running, stopped]

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert any(
        c[0] == "exec" and "s6-svc -wD" in c[-1] and "kill -TERM 1" not in c[-1]
        for c in calls
    )
    assert any(c[0] == "exec" and c[-1:] == ["sync"] for c in calls)
    assert any(c[-3:] == ["sh", "-c", "kill -TERM 1"] for c in calls)


def test_remove_force_warns_when_plain_stop_fails(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = running_list_output([name], [])
    fake_msb["inspect_json"] = inspect_output(tmp_path)
    fake_msb["fail_for"] = ["stop"]
    fake_msb["stderr"] = "stop failed"

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert ["remove", "--force", name] in fake_msb["calls"]
    assert f"Sandbox {name} is removed without a clean stop" in result.output
    assert "the last writes can be lost" in result.output.lower()


def test_remove_force_warns_when_stop_hangs(tmp_path, fake_msb, monkeypatch):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = running_list_output([name], [])
    fake_msb["inspect_json"] = inspect_output(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    monkeypatch.setattr(cli_module, "REMOVE_STOP_MARGIN_S", 0.05)
    original_load_config = cli_module.load_config

    def fast_stop_config(workspace):
        config = original_load_config(workspace)
        return replace(config, sandbox=replace(config.sandbox, stop_timeout=0.05))

    monkeypatch.setattr(cli_module, "load_config", fast_stop_config)
    gateway = fake_msb["gateway"]

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(gateway, "exec", hang)

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert ["remove", "--force", name] in fake_msb["calls"]
    assert f"Sandbox {name} is removed without a clean stop" in result.output
    assert "the last writes can be lost" in result.output.lower()


def inspect_with_named_volumes(tmp_path: Path, volumes: list[str]) -> str:
    """Build an inspect payload with the workspace bind and named volumes."""
    payload = json.loads(inspect_output(tmp_path))
    mounts = payload["config"]["spec"]["mounts"]
    for index, volume in enumerate(volumes):
        mounts.append({"type": "Named", "name": volume, "guest": f"/data/store{index}"})
    return json.dumps(payload)


def _volume_remove_calls(behavior: dict) -> list[list[str]]:
    """Return every recorded ``msb volume remove`` invocation."""
    return [
        call for call in behavior.get("calls", []) if call[:2] == ["volume", "remove"]
    ]


@pytest.mark.parametrize("volumes", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_remove_without_data_keeps_data_stores(tmp_path, fake_msb, volumes, force):
    name = "agents-a"
    data_volumes = ["agents-a.data.home", "agents-a.data.cache"]
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(Path("/somewhere/a"), data_volumes)
    }
    fake_msb["volume_list"] = json.dumps(
        [{"name": "agents-a-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )
    args = ["remove"]
    if force:
        args.append("-f")
    if volumes:
        args.append("--volumes")
    args += ["--workspace", str(tmp_path), "a"]

    result = runner.invoke(app, args, input=None if force else "y\n")

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    for volume in data_volumes:
        assert volume not in removed
        assert (
            f"Kept data store volume {volume}. Delete it with: "
            f"agent-circus msb volume rm {volume}" in result.output
        )
    if volumes:
        assert "agents-a-docker" in removed
    else:
        assert "agents-a-docker" not in removed


def test_remove_with_data_deletes_saved_stores_and_keeps_docker_volume(
    tmp_path, fake_msb
):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(Path("/somewhere/a"), ["agents-a.data.home"])
    }
    fake_msb["volume_list"] = json.dumps(
        [{"name": "agents-a-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )

    result = runner.invoke(
        app, ["remove", "-f", "--data", "--workspace", str(tmp_path), "a"]
    )

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert "agents-a.data.home" in removed
    assert "agents-a-docker" not in removed
    assert "✓ Deleted data store volume agents-a.data.home" in result.output
    assert "Kept docker volume agents-a-docker" in result.output


def test_remove_with_data_keeps_volumes_of_similar_project(tmp_path, fake_msb):
    fake_msb["stdout"] = list_output("agents-foo", "agents-foo-data")
    fake_msb["inspect_outputs"] = {
        "agents-foo": inspect_with_named_volumes(
            Path("/somewhere/foo"), ["agents-foo.data.home"]
        ),
        "agents-foo-data": inspect_with_named_volumes(
            Path("/somewhere/foo-data"), ["agents-foo-data.data.home"]
        ),
    }

    result = runner.invoke(
        app, ["remove", "-f", "--data", "--workspace", str(tmp_path), "foo"]
    )

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert "agents-foo.data.home" in removed
    assert "agents-foo-data.data.home" not in removed
    assert ["remove", "--force", "agents-foo"] in fake_msb["calls"]
    assert ["remove", "--force", "agents-foo-data"] not in fake_msb["calls"]


def test_remove_with_data_keeps_unprefixed_named_volume(tmp_path, fake_msb):
    name = "agents-foo"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(
            Path("/somewhere/foo"),
            [
                "agents-foo.data.home",
                "agents-foo-data.data.home",
                "shared-cache",
            ],
        )
    }

    result = runner.invoke(
        app, ["remove", "-f", "--data", "--workspace", str(tmp_path), "foo"]
    )

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert removed == ["agents-foo.data.home"]


def test_remove_with_data_prompt_names_stores_and_aborts_on_no(tmp_path, fake_msb):
    name = "agents-a"
    data_volumes = ["agents-a.data.alpha", "agents-a.data.beta"]
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(Path("/somewhere/a"), data_volumes)
    }

    result = runner.invoke(
        app,
        ["remove", "--data", "--workspace", str(tmp_path), "a"],
        input="n\n",
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    for volume in data_volumes:
        assert volume in result.output
    assert not [call for call in fake_msb["calls"] if call[0] == "remove"]
    assert _volume_remove_calls(fake_msb) == []


def test_remove_without_data_prompt_does_not_mention_data_stores(tmp_path, fake_msb):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(Path("/somewhere/a"), ["agents-a.data.home"])
    }

    result = runner.invoke(
        app,
        ["remove", "--workspace", str(tmp_path), "a"],
        input="n\n",
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "data store" not in result.output.lower()


def test_remove_failure_deletes_no_data_store(tmp_path, fake_msb):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(Path("/somewhere/a"), ["agents-a.data.home"])
    }
    fake_msb["fail_for"] = [name]
    fake_msb["stderr"] = "error: sandbox agents-a is running"

    result = runner.invoke(
        app, ["remove", "-f", "--data", "--workspace", str(tmp_path), "a"]
    )

    assert result.exit_code == 1
    assert "Error:" in result.output
    assert _volume_remove_calls(fake_msb) == []


def test_remove_data_delete_failure_tries_others_and_exits_one(tmp_path, fake_msb):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {
        name: inspect_with_named_volumes(
            Path("/somewhere/a"), ["agents-a.data.alpha", "agents-a.data.beta"]
        )
    }
    fake_msb["fail_for"] = ["agents-a.data.alpha"]
    fake_msb["stderr"] = "permission denied"

    result = runner.invoke(
        app, ["remove", "-f", "--data", "--workspace", str(tmp_path), "a"]
    )

    assert result.exit_code == 1
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert "agents-a.data.alpha" in removed
    assert "agents-a.data.beta" in removed
    assert (
        "Error: could not delete data store volume agents-a.data.alpha: "
        "msb failed: permission denied" in result.output
    )
    assert "✓ Deleted data store volume agents-a.data.beta" in result.output


@pytest.mark.parametrize(("data", "expected_code"), [(True, 1), (False, 0)])
def test_remove_unreadable_saved_config_keeps_stores(
    tmp_path, fake_msb, monkeypatch, data, expected_code
):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {name: inspect_output(Path("/somewhere/a"))}
    gateway = fake_msb["gateway"]
    original_saved_config = gateway.saved_config
    calls = 0

    async def flaky_saved_config(sandbox_name: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original_saved_config(sandbox_name)
        raise MsbCommandError("msb inspect failed", returncode=1)

    monkeypatch.setattr(gateway, "saved_config", flaky_saved_config)
    args = ["remove", "-f"]
    if data:
        args.append("--data")
    args += ["--workspace", str(tmp_path), "a"]

    result = runner.invoke(app, args)

    assert result.exit_code == expected_code
    assert gateway.remove_calls == [(name, {"force": True})]
    assert _volume_remove_calls(fake_msb) == []
    assert (
        "Warning: could not read which data stores a used. No data store was "
        "deleted. List all volumes with: agent-circus volumes" in result.output
    )


def test_remove_with_data_handles_stores_of_each_project(tmp_path, fake_msb):
    fake_msb["stdout"] = list_output("agents-alpha", "agents-beta")
    fake_msb["inspect_outputs"] = {
        "agents-alpha": inspect_with_named_volumes(
            Path("/somewhere/alpha"), ["agents-alpha.data.a"]
        ),
        "agents-beta": inspect_with_named_volumes(
            Path("/elsewhere/beta"), ["agents-beta.data.b"]
        ),
    }

    result = runner.invoke(
        app,
        ["remove", "-f", "--data", "--workspace", str(tmp_path), "alpha", "beta"],
    )

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert "agents-alpha.data.a" in removed
    assert "agents-beta.data.b" in removed


@pytest.mark.parametrize("volumes", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_destroy_without_data_keeps_data_stores(tmp_path, fake_msb, volumes, force):
    name = existing_workspace_project(fake_msb, tmp_path)
    data_volumes = [f"{name}.data.home", f"{name}.data.cache"]
    fake_msb["inspect_json"] = inspect_with_named_volumes(tmp_path, data_volumes)
    fake_msb["volume_list"] = json.dumps(
        [{"name": f"{name}-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )
    args = ["destroy"]
    if force:
        args.append("-f")
    if volumes:
        args.append("--volumes")
    args += ["--workspace", str(tmp_path)]

    result = runner.invoke(app, args, input=None if force else "y\n")

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    for volume in data_volumes:
        assert volume not in removed
        assert (
            f"Kept data store volume {volume}. Delete it with: "
            f"agent-circus msb volume rm {volume}" in result.output
        )
    if volumes:
        assert f"{name}-docker" in removed
    else:
        assert f"{name}-docker" not in removed


def test_destroy_with_data_deletes_saved_stores_and_keeps_docker_volume(
    tmp_path, fake_msb
):
    name = existing_workspace_project(fake_msb, tmp_path)
    volume = f"{name}.data.home"
    fake_msb["inspect_json"] = inspect_with_named_volumes(tmp_path, [volume])
    fake_msb["volume_list"] = json.dumps(
        [{"name": f"{name}-docker", "kind": "disk", "capacity_bytes": 5368709120}]
    )

    result = runner.invoke(
        app, ["destroy", "-f", "--data", "--workspace", str(tmp_path)]
    )

    assert result.exit_code == 0
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert volume in removed
    assert f"{name}-docker" not in removed
    assert f"✓ Deleted data store volume {volume}" in result.output
    assert f"Kept docker volume {name}-docker" in result.output


def test_destroy_with_data_prompt_names_stores_and_aborts_on_no(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    volume = f"{name}.data.home"
    fake_msb["inspect_json"] = inspect_with_named_volumes(tmp_path, [volume])

    result = runner.invoke(
        app, ["destroy", "--data", "--workspace", str(tmp_path)], input="n\n"
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert volume in result.output
    assert not [call for call in fake_msb["calls"] if call[0] == "remove"]
    assert _volume_remove_calls(fake_msb) == []


def test_destroy_without_data_prompt_does_not_mention_data_stores(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    fake_msb["inspect_json"] = inspect_with_named_volumes(
        tmp_path, [f"{name}.data.home"]
    )

    result = runner.invoke(app, ["destroy", "--workspace", str(tmp_path)], input="n\n")

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "data store" not in result.output.lower()


def test_destroy_failure_deletes_no_data_store(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    volume = f"{name}.data.home"
    fake_msb["inspect_json"] = inspect_with_named_volumes(tmp_path, [volume])
    fake_msb["fail_for"] = [name]
    fake_msb["stderr"] = f"error: sandbox {name} cannot be removed"

    result = runner.invoke(
        app, ["destroy", "-f", "--data", "--workspace", str(tmp_path)]
    )

    assert result.exit_code == 1
    assert "Error:" in result.output
    assert _volume_remove_calls(fake_msb) == []


def test_destroy_data_delete_failure_tries_others_and_exits_one(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    first = f"{name}.data.alpha"
    second = f"{name}.data.beta"
    fake_msb["inspect_json"] = inspect_with_named_volumes(tmp_path, [first, second])
    fake_msb["fail_for"] = [first]
    fake_msb["stderr"] = "permission denied"

    result = runner.invoke(
        app, ["destroy", "-f", "--data", "--workspace", str(tmp_path)]
    )

    assert result.exit_code == 1
    removed = [call[2] for call in _volume_remove_calls(fake_msb)]
    assert first in removed
    assert second in removed
    assert (
        f"Error: could not delete data store volume {first}: "
        "msb failed: permission denied" in result.output
    )


@pytest.mark.parametrize(("data", "expected_code"), [(True, 1), (False, 0)])
def test_destroy_unreadable_saved_config_keeps_stores(
    tmp_path, fake_msb, monkeypatch, data, expected_code
):
    name = existing_workspace_project(fake_msb, tmp_path)
    gateway = fake_msb["gateway"]
    original_saved_config = gateway.saved_config
    calls = 0

    async def flaky_saved_config(sandbox_name: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original_saved_config(sandbox_name)
        raise MsbCommandError("msb inspect failed", returncode=1)

    monkeypatch.setattr(gateway, "saved_config", flaky_saved_config)
    args = ["destroy", "-f"]
    if data:
        args.append("--data")
    args += ["--workspace", str(tmp_path)]

    result = runner.invoke(app, args)

    assert result.exit_code == expected_code
    assert gateway.remove_calls == [(name, {"force": True})]
    assert _volume_remove_calls(fake_msb) == []
    project = name.removeprefix("agents-")
    assert (
        f"Warning: could not read which data stores {project} used. No data "
        "store was deleted. List all volumes with: agent-circus volumes"
        in result.output
    )


def test_remove_with_data_prompt_omits_data_stores_when_none(tmp_path, fake_msb):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {name: inspect_output(Path("/somewhere/a"))}

    result = runner.invoke(
        app,
        ["remove", "--data", "--workspace", str(tmp_path), "a"],
        input="n\n",
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "data store" not in result.output.lower()


def test_remove_with_data_prompt_omits_data_stores_when_unreadable(
    tmp_path, fake_msb, monkeypatch
):
    name = "agents-a"
    fake_msb["stdout"] = list_output(name)
    fake_msb["inspect_outputs"] = {name: inspect_output(Path("/somewhere/a"))}
    gateway = fake_msb["gateway"]
    original_saved_config = gateway.saved_config
    calls = 0

    async def flaky_saved_config(sandbox_name: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original_saved_config(sandbox_name)
        raise MsbCommandError("msb inspect failed", returncode=1)

    monkeypatch.setattr(gateway, "saved_config", flaky_saved_config)
    result = runner.invoke(
        app,
        ["remove", "--data", "--workspace", str(tmp_path), "a"],
        input="n\n",
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "data store" not in result.output.lower()


def test_destroy_with_data_prompt_omits_data_stores_when_none(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)

    result = runner.invoke(
        app, ["destroy", "--data", "--workspace", str(tmp_path)], input="n\n"
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "data store" not in result.output.lower()


def test_destroy_with_data_prompt_omits_data_stores_when_unreadable(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path)
    gateway = fake_msb["gateway"]
    original_saved_config = gateway.saved_config
    calls = 0

    async def flaky_saved_config(sandbox_name: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original_saved_config(sandbox_name)
        raise MsbCommandError("msb inspect failed", returncode=1)

    monkeypatch.setattr(gateway, "saved_config", flaky_saved_config)
    result = runner.invoke(
        app, ["destroy", "--data", "--workspace", str(tmp_path)], input="n\n"
    )

    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "data store" not in result.output.lower()
