"""Tests for the agent-circus remove (rm) command."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import CallsGateway
from fake_gateway import FakeGateway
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
        if self.behavior.get("fail_for") and any(
            fail in args for fail in self.behavior["fail_for"]
        ):
            raise MsbCommandError(
                f"msb failed: {self.behavior.get('stderr', '')}",
                returncode=self.behavior.get("fail_code", 1),
                stderr=self.behavior.get("stderr", ""),
            )
        stdout = self.behavior.get("stdout", "[]")
        if args[0] == "list" and "--running" in args:
            # Like msb: --running lists only the running sandboxes.
            entries = json.loads(stdout)
            stdout = json.dumps([e for e in entries if e.get("status") == "Running"])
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
        ["remove", "--force", name],
    ]
    project = name.removeprefix("agents-")
    assert f"✓ Removed project {project}" in result.output
    assert name not in result.output


def test_remove_sdk_backend_removes_through_the_gateway(
    tmp_path, fake_msb, monkeypatch
):
    """The sdk backend removes through gateway.remove(force=True)."""
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    name = existing_workspace_project(fake_msb, tmp_path)

    result = runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert gateway.remove_calls == [name]
    assert not [c for c in fake_msb["calls"] if c[0] == "remove"]
    # The target resolution (list + inspect) keeps the binary calls.
    assert ["inspect", name, "--format", "json"] in fake_msb["calls"]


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
