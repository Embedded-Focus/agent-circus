"""Tests for the agent-circus lifecycle commands: up, stop, start, destroy."""

import contextlib
import json
import logging
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import CallsGateway
from fake_gateway import FakeGateway
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import _boot_settings_sdk, app
from agent_circus.config import (
    GUEST_HOME,
    ROUTER_GUEST_PORT,
    UV_PROJECT_ENVIRONMENT_DEFAULT,
    parse_config,
    sandbox_name_for_workspace,
)
from agent_circus.exceptions import MsbCommandError
from agent_circus.gitconfig import (
    GIT_GUEST_DIR,
    GIT_GUEST_HOST_CONFIG,
    GIT_GUEST_MANAGED_CONFIG,
    GIT_GUEST_SIGNING_KEY,
)
from agent_circus.gitworktree import GIT_WRAPPER_GUEST_PATH
from agent_circus.msb import KvmProblem
from agent_circus.ssh_agent import agent_link_path
from agent_circus.volumes import format_capacity

runner = CliRunner()


@contextlib.contextmanager
def capture_cli_debug_records():
    """Capture log records from the ``agent_circus.cli`` logger at DEBUG level.

    Attaches a handler directly to the CLI logger because
    ``setup_logging(force=True)`` replaces root handlers during the
    command run, which would lose a caplog-attached handler.

    :yields: List that collects the emitted :class:`logging.LogRecord`.
    """
    cli_logger = logging.getLogger("agent_circus.cli")
    records: list[logging.LogRecord] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = CaptureHandler(level=logging.DEBUG)
    cli_logger.addHandler(handler)
    old_level = cli_logger.level
    cli_logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        cli_logger.removeHandler(handler)
        cli_logger.setLevel(old_level)


def kvm_group_problem() -> KvmProblem:
    """Return the KVM problem for an account outside the ``kvm`` group.

    :returns: The no-access problem with its remedy.
    """
    return KvmProblem(
        summary=("You cannot use KVM: you have no read and write access to /dev/kvm."),
        remedy=(
            "Add your account to the kvm group with: "
            "sudo usermod -aG kvm $USER. Then log out and log in again."
        ),
    )


def debug_messages(records: list[logging.LogRecord]) -> list[str]:
    """Return the messages of DEBUG-level records as strings.

    :param records: Records collected by :func:`capture_cli_debug_records`.
    :returns: Message texts of the records logged at DEBUG level.
    """
    return [
        record.getMessage() for record in records if record.levelno == logging.DEBUG
    ]


class FakeInvoker:
    """Records invocations; scripted per-subcommand behavior."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[:2] == ["volume", "list"]:
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("volume_list", "[]"),
                stderr="",
            )
        if args[0] == "run" and self.behavior.get("run_stderr"):
            raise MsbCommandError(
                f"msb run --detach failed: {self.behavior['run_stderr']}",
                returncode=1,
                stderr=self.behavior["run_stderr"],
            )
        if args[0] == "run" and self.behavior.get("run_error"):
            raise MsbCommandError(self.behavior["run_error"], returncode=1)
        if args[0] == "start" and self.behavior.get("start_error"):
            raise MsbCommandError(self.behavior["start_error"], returncode=1)
        if args[:2] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=self.behavior.get("inspect_rc", 1),
                stdout="",
                stderr="",
            )
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("inspect_json", "{}"),
                stderr="",
            )
        if args[0] == "exec" and args[-2:] == ["cat", "/proc/1/comm"]:
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("pid1", "init.krun\n"),
                stderr="",
            )
        if args[0] == "exec" and args[-3:] == ["sh", "-c", "kill -TERM 1"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "list":
            list_outputs = self.behavior.get("list_outputs")
            if list_outputs:
                if len(list_outputs) > 1:
                    return SimpleNamespace(
                        returncode=0, stdout=list_outputs.pop(0), stderr=""
                    )
                return SimpleNamespace(returncode=0, stdout=list_outputs[0], stderr="")
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("list_output", json.dumps([])),
                stderr="",
            )
        if args[0] == "exec" and args[-2:] == ["docker", "info"]:
            # dockerd probe: succeed only when enabled
            if not self.behavior.get("dockerd_ready", True):
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="permission denied"
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "exec" and "ssh-add" in args:
            # SSH agent probe: exit code scripted via ssh_add_rcs (one per
            # call, last one repeats) or ssh_add_rc
            rcs = self.behavior.get("ssh_add_rcs")
            rc = rcs.pop(0) if rcs and len(rcs) > 1 else (rcs or [None])[0]
            if rc is None:
                rc = self.behavior.get("ssh_add_rc", 0)
            return SimpleNamespace(returncode=rc, stdout="", stderr="")
        if args[0] == "exec" and any("BEGIN agent-circus hosts" in a for a in args):
            # hosts block write: exit code scripted via hosts_rc
            return SimpleNamespace(
                returncode=self.behavior.get("hosts_rc", 0), stdout="", stderr=""
            )
        if args[0] == "exec" and "trust.json" in args[-1]:
            if self.behavior.get("trust_fail"):
                return SimpleNamespace(returncode=1, stdout="", stderr="denied")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "exec" and any("host-cas.pem" in a for a in args):
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("host_cas_stdout", ""),
                stderr="",
            )
        if args[0] == "exec" and any(GIT_GUEST_MANAGED_CONFIG in a for a in args):
            # managed git config write: exit code scripted via gitconfig_rc
            return SimpleNamespace(
                returncode=self.behavior.get("gitconfig_rc", 0),
                stdout="",
                stderr="",
            )
        if args[0] == "exec" and GIT_WRAPPER_GUEST_PATH in args:
            # git wrapper install: exit code scripted via git_wrapper_rc
            return SimpleNamespace(
                returncode=self.behavior.get("git_wrapper_rc", 0), stdout="", stderr=""
            )
        if args[0] == "load" and self.behavior.get("load_fail"):
            raise MsbCommandError("msb load failed", returncode=1)
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def fake_msb(monkeypatch, tmp_path):
    """Patch the CLI invoker, config loading, and host subprocess calls.

    The default ``inspect_json`` classifies as the workspace's own
    project (a bind mount recording *tmp_path*), so tests that list an
    existing sandbox pass the ownership check unless they override the
    inspect output.
    """
    FakeInvoker.behavior = {}
    host_calls: list[list[str]] = []

    def fake_host_run(args, **kwargs):
        host_calls.append(list(args))
        if "--output" in args:
            Path(args[args.index("--output") + 1]).touch()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(cli_module.subprocess, "run", fake_host_run)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    monkeypatch.setattr(cli_module, "SSH_AGENT_PROBE_DELAY", 0)
    monkeypatch.setattr(cli_module, "STOP_POLL_INTERVAL", 0)
    FakeInvoker.behavior["host_calls"] = host_calls
    FakeInvoker.behavior["inspect_rc"] = 0  # image cached by default
    FakeInvoker.behavior["inspect_json"] = json.dumps(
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
    )
    fake_gateway = CallsGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: fake_gateway)
    FakeInvoker.behavior["gateway"] = fake_gateway
    FakeInvoker.behavior["calls"] = FakeInvoker.behavior.setdefault("calls", [])
    return FakeInvoker.behavior


def test_up_reuses_running_sandbox_when_current_image_is_missing(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps(
        [
            {
                "name": name,
                "status": "Running",
                "image": "docker.io/library/msb-agents:26",
            }
        ]
    )
    fake_msb["inspect_rc"] = 1
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["host_calls"] == []
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "start", "load")]


def warning_messages(records: list[logging.LogRecord]) -> list[str]:
    """Return the messages of WARNING-level records as strings.

    :param records: Records collected by :func:`capture_cli_debug_records`.
    :returns: Message texts of the records logged at WARNING level.
    """
    return [
        record.getMessage() for record in records if record.levelno == logging.WARNING
    ]


def test_up_warns_when_sandbox_uses_another_image(tmp_path, fake_msb, monkeypatch):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps(
        [
            {
                "name": name,
                "status": "Running",
                "image": "localhost/agent-circus:111111111111",
            }
        ]
    )
    monkeypatch.setattr(
        cli_module,
        "current_composite_tag",
        lambda *a, **k: "localhost/agent-circus:222222222222",
    )
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    warnings = "\n".join(warning_messages(records))
    assert "uses image localhost/agent-circus:111111111111" in warnings
    assert "the current image is localhost/agent-circus:222222222222" in warnings
    assert "agent-circus rm -f && agent-circus up." in warnings


def test_up_does_not_warn_when_sandbox_uses_current_image(
    tmp_path, fake_msb, monkeypatch
):
    name = sandbox_name_for_workspace(tmp_path)
    monkeypatch.setattr(
        cli_module,
        "current_composite_tag",
        lambda *a, **k: "localhost/agent-circus:222222222222",
    )
    fake_msb["list_output"] = json.dumps(
        [
            {
                "name": name,
                "status": "Running",
                "image": "localhost/agent-circus:222222222222",
            }
        ]
    )
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not any("uses image" in m for m in warning_messages(records))


def test_up_does_not_warn_when_msb_reports_no_image(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not any("uses image" in m for m in warning_messages(records))


def test_start_warns_when_sandbox_uses_another_image(tmp_path, fake_msb, monkeypatch):
    monkeypatch.setattr(
        cli_module,
        "current_composite_tag",
        lambda *a, **k: "localhost/agent-circus:222222222222",
    )
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps(
        [
            {
                "name": name,
                "status": "Stopped",
                "image": "localhost/agent-circus:111111111111",
            }
        ]
    )
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    warnings = "\n".join(warning_messages(records))
    assert "uses image localhost/agent-circus:111111111111" in warnings
    assert "agent-circus rm -f && agent-circus up." in warnings


def test_up_stops_before_boot_without_kvm_access(tmp_path, fake_msb, monkeypatch):
    monkeypatch.setattr(cli_module, "kvm_access_problem", kvm_group_problem)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "kvm group" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_prints_msb_run_failure_without_traceback(tmp_path, fake_msb):
    fake_msb["run_error"] = (
        "msb run --name failed with exit code 1: error: failed to start"
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Error: msb run --name failed" in result.output
    assert "Traceback" not in result.output


def test_start_prints_msb_start_failure_without_traceback(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])
    fake_msb["start_error"] = (
        f"msb start --name {name} failed with exit code 1: error: failed to start"
    )
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Error: msb start --name" in result.output
    assert "Traceback" not in result.output


def test_start_stops_without_kvm_access(tmp_path, fake_msb, monkeypatch):
    name = sandbox_name_for_workspace(tmp_path)
    entry = json.dumps([{"name": name, "status": "Stopped"}])
    # The first list call (host-wide target lookup) finds the sandbox; the
    # second (--running probe) must not, so start really starts it.
    fake_msb["list_outputs"] = [entry, "[]"]
    monkeypatch.setattr(cli_module, "kvm_access_problem", kvm_group_problem)
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "kvm group" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "start"]


def test_up_starts_stopped_sandbox_only_with_kvm_access(
    tmp_path, fake_msb, monkeypatch
):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])
    monkeypatch.setattr(cli_module, "kvm_access_problem", kvm_group_problem)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "kvm group" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "start"]


def test_up_prints_msb_start_failure_without_traceback(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])
    fake_msb["start_error"] = (
        f"msb start --name {name} failed with exit code 1: error: failed to start"
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "Traceback" not in result.output


def test_up_boots_fresh_sandbox_with_documented_workflow(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    _enable_docker(tmp_path)
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    boot = boots[0]
    assert boot["name"] == name
    assert boot["memory_mib"] == 4096
    assert (str(tmp_path), "/workspace", False) in boot["mounts"]
    assert boot["network_mode"] == "public,private"
    assert boot["workdir"] == "/workspace"
    assert boot["docker_disk_mib"] == 10240
    assert boot["init"] == "auto"
    assert boot["env"] == {
        "UV_PROJECT_ENVIRONMENT": UV_PROJECT_ENVIRONMENT_DEFAULT,
        # From the [env] table of the selected claude-code harness.
        "NODE_OPTIONS": "--max-old-space-size=4096",
        "CIRCUS_DOCKERD_SHUTDOWN_TIMEOUT": "20",
    }
    assert boot["image"] == "localhost/agent-circus:aaaaaaaaaaaa"
    assert any("dockerd is ready" in message for message in debug_messages(records))


def test_up_reports_running_project_and_next_step(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    project = name.removeprefix("agents-")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert (
        f"✓ Project {project} is running. Start an agent with: agent-circus exec"
        in result.output
    )


def test_up_sdk_backend_boots_through_the_gateway(tmp_path, fake_msb, monkeypatch):
    """The sdk backend maps the same boot settings into gateway.boot()."""
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    name = sandbox_name_for_workspace(tmp_path)
    _enable_docker(tmp_path)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    # The boot itself went through the gateway; no msb run call.
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]
    boot = gateway.boot_calls[0]
    assert boot["name"] == name
    assert boot["image"] == "localhost/agent-circus:aaaaaaaaaaaa"
    assert boot["memory_mib"] == 4096
    # The workspace share is the canonical project-root mount; the
    # harness config and skill mounts join it (default selection).
    assert (str(tmp_path), "/workspace", False) in boot["mounts"]
    assert boot["docker_disk_mib"] == 10240
    assert boot["network_mode"] == "public,private"
    assert boot["init"] == "auto"
    assert boot["workdir"] == "/workspace"
    assert boot["env"]["CIRCUS_DOCKERD_SHUTDOWN_TIMEOUT"] == "20"
    # The router forward is part of the published ports.
    router_forward = [
        p for p in boot["ports"] if p[2] == ROUTER_GUEST_PORT and p[3] == "tcp"
    ]
    assert len(router_forward) == 1
    # Post-boot provisioning runs through the gateway exec too (Phase 4):
    # the trust/copy/hosts/ssh/git setup are guest exec calls.
    assert gateway.exec_calls


def test_up_reports_reused_project_and_next_step(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    project = name.removeprefix("agents-")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert (
        f"✓ Project {project} is running. Start an agent with: agent-circus exec"
        in result.output
    )
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "start")]


def test_start_reports_project_name(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    project = name.removeprefix("agents-")
    entry = json.dumps([{"name": name, "status": "Stopped"}])
    fake_msb["list_outputs"] = [entry, "[]"]
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"✓ Started project {project}" in result.output
    # The sandbox name may appear in warnings; the success line must not.
    for line in result.output.splitlines():
        if line.startswith("✓"):
            assert "agents-" not in line


def test_up_injects_uv_project_environment(tmp_path, fake_msb):
    """The default venv path is persisted in the sandbox environment."""
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boot = fake_msb["gateway"].boot_calls[0]
    assert boot["env"]["UV_PROJECT_ENVIRONMENT"] == UV_PROJECT_ENVIRONMENT_DEFAULT


def test_up_skips_uv_project_environment_when_disabled(tmp_path, fake_msb):
    """[uv] project_environment = false injects nothing."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[uv]\nproject_environment = false\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boot = fake_msb["gateway"].boot_calls[0]
    assert "UV_PROJECT_ENVIRONMENT" not in boot["env"]


def test_up_keeps_env_table_uv_project_environment(tmp_path, fake_msb):
    """A user-set UV_PROJECT_ENVIRONMENT in [env] wins over the default."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[env]\nUV_PROJECT_ENVIRONMENT = "/root/venvs/workspaces"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boot = fake_msb["gateway"].boot_calls[0]
    assert boot["env"]["UV_PROJECT_ENVIRONMENT"] == "/root/venvs/workspaces"


def test_boot_settings_sdk_maps_shadow_masks_read_only(tmp_path):
    """Shadow masks are always read-only; shares keep their options.

    All masks share one host shadow source file, so a writable mask
    would leak guest writes into every other sandbox's masks.
    """
    config = parse_config({})
    mask_host = tmp_path / "shadow-source"
    settings = _boot_settings_sdk(
        config,
        tmp_path,
        None,
        image="localhost/ac:1",
        sandbox_mounts=[
            (str(tmp_path), "/workspace"),
            ("/srv/ro-share", "/srv/ro:ro"),
            ("/srv/rw-share", "/srv/rw:rw"),
        ],
        shadow_masks=[(str(mask_host), "/workspace/.env")],
        port_forwards=(),
        docker_volume=None,
        uv_environment=None,
    )

    mounts = settings["mounts"]
    # The workspace share stays read-write.
    assert (str(tmp_path), "/workspace", False) in mounts
    # A share's ":ro" option maps to read-only.
    assert ("/srv/ro-share", "/srv/ro", True) in mounts
    assert ("/srv/rw-share", "/srv/rw", False) in mounts
    # The mask is read-only even though its guest spec carries no
    # option (resolve_shadow_masks returns bare guest paths).
    assert (str(mask_host), "/workspace/.env", True) in mounts


def _write_settings_config(
    tmp_path: Path, enabled: list[str], settings: str = ""
) -> None:
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text(
        "[harnesses]\nenabled = ["
        + ", ".join(f'"{name}"' for name in enabled)
        + "]\n"
        + settings
    )


def _write_alpha_settings_definition(tmp_path: Path) -> None:
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "alpha",
        MINIMAL_HARNESS_TOML.format(name="alpha")
        + """[settings.model]
description = "Model name on the server"
required = true

[settings.webapp_password]
description = "Password of the web interface"
host_env = "TEST_WEBAPP_PASSWORD"
required = true
""",
    )


def _write_beta_settings_definition(tmp_path: Path) -> None:
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "beta",
        MINIMAL_HARNESS_TOML.format(name="beta")
        + """[settings.token]
description = "Access token"
required = true
""",
    )


def _track_prepare_image(monkeypatch, cli_module):
    original = cli_module.prepare_composite_image
    calls: list[object] = []

    def tracking(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(cli_module, "prepare_composite_image", tracking)
    return calls


def test_up_stops_before_image_when_required_settings_are_missing(
    tmp_path, fake_msb, monkeypatch
):
    _write_settings_config(tmp_path, ["alpha", "beta"])
    _write_alpha_settings_definition(tmp_path)
    _write_beta_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)
    prepared = _track_prepare_image(monkeypatch, cli_module)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "Error: the sandbox cannot start, because these harness settings are missing:"
        in result.output
    )
    assert "  alpha.model: Model name on the server" in result.output
    assert "    Set model in [harnesses.alpha.settings]." in result.output
    assert "  alpha.webapp_password: Password of the web interface" in result.output
    assert "    Set the host variable TEST_WEBAPP_PASSWORD." in result.output
    assert "  beta.token: Access token" in result.output
    assert "    Set token in [harnesses.beta.settings]." in result.output
    assert prepared == []
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "start")]


def test_up_rejects_secret_in_config_without_printing_value(
    tmp_path, fake_msb, monkeypatch
):
    _write_settings_config(
        tmp_path,
        ["alpha"],
        '[harnesses.alpha.settings]\nwebapp_password = "file-secret-value"\n',
    )
    _write_alpha_settings_definition(tmp_path)
    prepared = _track_prepare_image(monkeypatch, cli_module)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "TEST_WEBAPP_PASSWORD" in result.output
    assert "file-secret-value" not in result.output
    assert prepared == []
    assert fake_msb["gateway"].boot_calls == []


def test_up_warns_when_running_sandbox_lacks_required_settings(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_alpha_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert (
        "These harness settings are missing. The next start of the sandbox "
        "will fail:" in result.output
    )
    assert "  alpha.model: Model name on the server" in result.output
    assert "    Set the host variable TEST_WEBAPP_PASSWORD." in result.output
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []


def test_exec_running_sandbox_prints_nothing_about_missing_settings(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_alpha_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)

    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])

    assert result.exit_code == 0
    assert "settings are missing" not in result.output
    assert "Model name on the server" not in result.output


def test_exec_stops_before_boot_when_required_settings_are_missing(
    tmp_path, fake_msb, monkeypatch
):
    _write_settings_config(tmp_path, ["alpha"])
    _write_alpha_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)
    prepared = _track_prepare_image(monkeypatch, cli_module)

    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])

    assert result.exit_code == 1
    assert "the sandbox cannot start" in result.output
    assert prepared == []
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []


def _write_hook_secret_settings_definition(tmp_path: Path) -> None:
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "alpha",
        MINIMAL_HARNESS_TOML.format(name="alpha")
        + """[settings.token]
description = "Secret token"
host_env = "TEST_SECRET"
required = true

[hooks.startup]
file = "startup.sh"
required = false
""",
        files={"startup.sh": "echo alpha\n"},
    )


def test_exec_running_sandbox_with_hook_and_missing_secret_prints_no_warning(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_hook_secret_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_SECRET", raising=False)

    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])

    assert result.exit_code == 0
    assert "settings" not in result.output.lower()
    assert "Skipping" not in result.output


def test_up_running_sandbox_with_hook_and_missing_secret_warns(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_hook_secret_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_SECRET", raising=False)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert (
        "These harness settings are missing. The next start of the sandbox "
        "will fail:" in result.output
    )
    assert "Skipping the harness-alpha hook" in result.output


def test_start_with_running_sandbox_and_missing_settings_exits_zero(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_alpha_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)

    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])

    assert result.exit_code == 0


def test_start_stops_before_start_when_required_settings_are_missing(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Stopped")
    entry = fake_msb["list_output"]
    fake_msb["list_outputs"] = [entry, "[]"]
    _write_settings_config(tmp_path, ["alpha"])
    _write_alpha_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)

    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "the sandbox cannot start" in result.output
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []
    assert not [c for c in fake_msb["calls"] if c[0] == "start"]


def test_commands_work_without_missing_setting_values(tmp_path, fake_msb, monkeypatch):
    _write_settings_config(tmp_path, ["alpha"])
    _write_alpha_settings_definition(tmp_path)
    monkeypatch.delenv("TEST_WEBAPP_PASSWORD", raising=False)
    existing_workspace_project(fake_msb, tmp_path, status="Running")

    assert runner.invoke(app, ["ps", "--workspace", str(tmp_path)]).exit_code == 0
    assert runner.invoke(app, ["stop", "--workspace", str(tmp_path)]).exit_code == 0
    assert runner.invoke(app, ["rm", "-f", "--workspace", str(tmp_path)]).exit_code == 0
    assert runner.invoke(app, ["build", "--workspace", str(tmp_path)]).exit_code == 0
    assert (
        runner.invoke(app, ["harness", "list", "--workspace", str(tmp_path)]).exit_code
        == 0
    )


def _write_invalid_port_harness_definition(tmp_path: Path) -> None:
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "alpha",
        MINIMAL_HARNESS_TOML.format(name="alpha")
        + """[[daemons]]
name = "web"
command = ["run"]
port = 4096

[hooks.startup]
file = "startup.sh"
required = false
""",
        files={"startup.sh": "echo alpha\n"},
    )


def test_up_without_sandbox_rejects_invalid_proxy_port_before_boot(
    tmp_path, fake_msb, monkeypatch
):
    _write_settings_config(tmp_path, ["alpha"])
    _write_invalid_port_harness_definition(tmp_path)
    monkeypatch.setenv("AGENT_CIRCUS_PROXY_PORT", "abc")

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "Error: AGENT_CIRCUS_PROXY_PORT must be an integer in range 1..65535"
        in result.output
    )
    assert "Traceback" not in result.output
    assert "ConfigurationError" not in result.output
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "start")]


def test_up_with_running_sandbox_rejects_invalid_proxy_port(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_invalid_port_harness_definition(tmp_path)
    monkeypatch.setenv("AGENT_CIRCUS_PROXY_PORT", "abc")

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "Error: AGENT_CIRCUS_PROXY_PORT must be an integer in range 1..65535"
        in result.output
    )
    assert "Traceback" not in result.output
    assert "ConfigurationError" not in result.output
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []


def test_exec_with_running_sandbox_rejects_invalid_proxy_port(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _write_settings_config(tmp_path, ["alpha"])
    _write_invalid_port_harness_definition(tmp_path)
    monkeypatch.setenv("AGENT_CIRCUS_PROXY_PORT", "abc")

    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])

    assert result.exit_code == 1
    assert (
        "Error: AGENT_CIRCUS_PROXY_PORT must be an integer in range 1..65535"
        in result.output
    )
    assert "Traceback" not in result.output
    assert "ConfigurationError" not in result.output
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []


def test_start_with_stopped_sandbox_rejects_invalid_proxy_port(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Stopped")
    entry = fake_msb["list_output"]
    fake_msb["list_outputs"] = [entry, "[]"]
    _write_settings_config(tmp_path, ["alpha"])
    _write_invalid_port_harness_definition(tmp_path)
    monkeypatch.setenv("AGENT_CIRCUS_PROXY_PORT", "abc")

    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "Error: AGENT_CIRCUS_PROXY_PORT must be an integer in range 1..65535"
        in result.output
    )
    assert "Traceback" not in result.output
    assert "ConfigurationError" not in result.output
    assert fake_msb["gateway"].boot_calls == []
    assert fake_msb["gateway"].start_calls == []
    assert not [c for c in fake_msb["calls"] if c[0] == "start"]


def _enable_docker(tmp_path: Path, size: str = "10G") -> None:
    """Write a config that opts into docker via a dedicated disk.

    Keeps the git worktree mirror off so the tests stay independent of
    the ``worktree_mirror`` default.
    """
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(
        f'[msb.sandbox]\ndocker_disk = "{size}"\n'
        "[git]\nworktree_mirror = false\n".encode()
    )


def _enable_persistent_docker(tmp_path: Path, size: str = "10G") -> None:
    """Write a config that opts into a persistent docker volume."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(
        f'[msb.sandbox]\ndocker_disk = "{size}"\ndocker_disk_persist = true\n'.encode()
    )


def test_up_skips_dockerd_probe_when_docker_is_disabled(tmp_path, fake_msb):
    """No disk config means no usable docker: no probe, only a debug note."""
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    probe_calls = [
        c for c in fake_msb["calls"] if c[0] == "exec" and c[-2:] == ["docker", "info"]
    ]
    assert probe_calls == []
    assert not any("dockerd is ready" in message for message in debug_messages(records))
    enabled = [r for r in records if "docker is not enabled" in r.getMessage()]
    assert enabled and all(r.levelno == logging.DEBUG for r in enabled)
    debug_notes = "\n".join(debug_messages(records))
    assert "docker_disk" in debug_notes  # the fix is actionable


def test_up_warns_docker_disabled_when_reusing_running_sandbox(tmp_path, fake_msb):
    """The reuse path must note docker unavailability, not silently skip."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps(
        [{"name": name, "status": "Running", "id": "abc"}]
    )
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]
    enabled = [r for r in records if "docker is not enabled" in r.getMessage()]
    assert enabled and all(r.levelno == logging.DEBUG for r in enabled)


def test_up_reuses_running_sandbox(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "already running" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "start")]


def test_up_starts_stopped_sandbox(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["start", name] in fake_msb["calls"]
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_starts_stopped_sandbox_through_the_gateway(tmp_path, fake_msb):
    """An existing stopped sandbox starts through the gateway, like start."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    gateway = fake_msb["gateway"]
    assert gateway.start_calls == [name]
    assert gateway.boot_calls == []
    # The start argv the gateway fake replayed is the only one.
    assert [c for c in fake_msb["calls"] if c[0] in ("run", "start")] == [
        ["start", name]
    ]


def test_up_passes_trust_host_cas_when_configured(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[msb.network]\ntrust_host_cas = true\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    assert boots[0]["trust_host_cas"] is True


def test_up_warns_on_trust_host_cas_drift_when_enabled_but_absent(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[msb.network]\ntrust_host_cas = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["host_cas_stdout"] = "absent\n"
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "trust_host_cas" in result.output
    assert "re-create" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_warns_on_trust_host_cas_drift_when_disabled_but_present(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["host_cas_stdout"] = "present\n"
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "trust_host_cas" in result.output
    assert "re-create" in result.output


def test_up_does_not_warn_when_trust_host_cas_matches(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[msb.network]\ntrust_host_cas = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["host_cas_stdout"] = "present\n"
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "trust_host_cas" not in result.output


def _inspect_with_label(tmp_path: Path, label: str) -> str:
    """Build an inspect payload carrying the sdk boot's trust label."""
    return json.dumps(
        {
            "config": {
                "labels": {"agent-circus.trust-host-cas": label},
                "spec": {
                    "mounts": [
                        {"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}
                    ]
                },
            }
        }
    )


def test_up_sdk_boot_label_prevents_the_false_drift_warning(tmp_path, fake_msb):
    """A label recording the shipped CAs wins over the guest file probe.

    The sdk boot writes the guest bundle through a pre-boot patch, so
    the msb-created ``/.msb/tls/host-cas.pem`` does not exist; without
    the label the probe reported a false drift on every up.
    """
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[msb.network]\ntrust_host_cas = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = _inspect_with_label(tmp_path, "true")
    # The probe would report "absent" for an sdk-booted sandbox.
    fake_msb["host_cas_stdout"] = "absent\n"

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "trust_host_cas" not in result.output
    # The label decided, so the guest probe never ran.
    assert not any("host-cas.pem" in " ".join(c) for c in fake_msb["calls"])


def test_up_warns_when_the_label_contradicts_the_config(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[msb.network]\ntrust_host_cas = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = _inspect_with_label(tmp_path, "false")

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "trust_host_cas" in result.output
    assert "re-create" in result.output


def test_up_without_a_label_falls_back_to_the_guest_probe(tmp_path, fake_msb):
    """Binary-booted sandboxes carry no label; the probe decides."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = json.dumps(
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
    fake_msb["host_cas_stdout"] = "present\n"

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "trust_host_cas" in result.output
    assert any("host-cas.pem" in " ".join(c) for c in fake_msb["calls"])


def test_up_ignores_trust_host_cas_probe_without_answer(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[msb.network]\ntrust_host_cas = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "trust_host_cas" not in result.output


def test_start_warns_on_trust_host_cas_drift(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["host_cas_stdout"] = "present\n"
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["start", name] in fake_msb["calls"]
    assert "trust_host_cas" in result.output
    assert "re-create" in result.output


def _enable_git(tmp_path: Path, extra: str = "") -> str:
    """Write a config with a [git] table; return the fake host HOME path."""
    home = tmp_path / "git-home"
    home.mkdir(exist_ok=True)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(f"[git]\n{extra}".encode())
    return str(home)


def test_up_forwards_git_config_when_git_table_present(tmp_path, fake_msb, monkeypatch):
    home = _enable_git(tmp_path)
    monkeypatch.setenv("HOME", home)
    host_gitconfig = Path(home) / ".gitconfig"
    host_gitconfig.write_text("[user]\n\temail = host@example.com\n")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    writes = [
        c
        for c in fake_msb["calls"]
        if c[0] == "exec" and any(GIT_GUEST_DIR in a for a in c)
    ]
    assert writes, "expected the managed gitconfig exec"
    copies = [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[3] == f"{name}:{GIT_GUEST_HOST_CONFIG}"
    ]
    assert copies == [
        ["copy", "-q", str(host_gitconfig), f"{name}:{GIT_GUEST_HOST_CONFIG}"]
    ]


def test_up_skips_git_forwarding_without_git_table(tmp_path, fake_msb, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [c for c in fake_msb["calls"] if any(GIT_GUEST_DIR in a for a in c)]


def test_up_warns_when_explicit_git_config_missing(tmp_path, fake_msb, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _enable_git(tmp_path, 'config_path = "/nonexistent/gitconfig"\n')
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "not found on the host" in result.output
    name = sandbox_name_for_workspace(tmp_path)
    assert not [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[-1] == f"{name}:{GIT_GUEST_HOST_CONFIG}"
    ]


def test_up_copies_valid_signing_key(tmp_path, fake_msb, monkeypatch, ssh_environ):
    home = _enable_git(
        tmp_path,
        'signing_key_path = "~/.ssh/id_ed25519.pub"\n[ssh]\n',
    )
    monkeypatch.setenv("HOME", home)
    key = Path(home) / ".ssh" / "id_ed25519.pub"
    key.parent.mkdir()
    key.write_text("ssh-ed25519 AAAAExample user@host\n")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    copies = [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[3] == f"{name}:{GIT_GUEST_SIGNING_KEY}"
    ]
    assert copies == [["copy", "-q", str(key), f"{name}:{GIT_GUEST_SIGNING_KEY}"]]


def test_up_refuses_private_signing_key(tmp_path, fake_msb, monkeypatch, ssh_environ):
    home = _enable_git(
        tmp_path,
        'signing_key_path = "~/.ssh/id_ed25519"\n[ssh]\n',
    )
    monkeypatch.setenv("HOME", home)
    (Path(home) / ".gitconfig").write_text("[user]\n\temail = host@example.com\n")
    key = Path(home) / ".ssh" / "id_ed25519"
    key.parent.mkdir()
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END-----\n")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "signing key" in result.output
    assert not [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[3] == f"{name}:{GIT_GUEST_SIGNING_KEY}"
    ]
    writes = [
        c
        for c in fake_msb["calls"]
        if c[0] == "exec" and any(GIT_GUEST_DIR in a for a in c)
    ]
    assert writes
    assert "signingkey" not in writes[0][-4]


def test_up_warns_when_signing_key_without_ssh(tmp_path, fake_msb, monkeypatch):
    home = _enable_git(tmp_path, 'signing_key_path = "~/.ssh/id_ed25519.pub"\n')
    monkeypatch.setenv("HOME", home)
    key = Path(home) / ".ssh" / "id_ed25519.pub"
    key.parent.mkdir()
    key.write_text("ssh-ed25519 AAAAExample user@host\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "[ssh] is not configured" in result.output


def test_up_continues_when_gitconfig_script_fails(tmp_path, fake_msb, monkeypatch):
    home = _enable_git(tmp_path)
    monkeypatch.setenv("HOME", home)
    (Path(home) / ".gitconfig").write_text("[user]\n\temail = host@example.com\n")
    fake_msb["gitconfig_rc"] = 1
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Could not write the git config" in result.output
    assert not [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[-1] == f"{name}:{GIT_GUEST_HOST_CONFIG}"
    ]


def test_start_refreshes_git_config(tmp_path, fake_msb, monkeypatch):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    home = _enable_git(tmp_path)
    monkeypatch.setenv("HOME", home)
    host_gitconfig = Path(home) / ".gitconfig"
    host_gitconfig.write_text("[user]\n\temail = host@example.com\n")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["start", name] in fake_msb["calls"]
    writes = [
        c
        for c in fake_msb["calls"]
        if c[0] == "exec" and any(GIT_GUEST_DIR in a for a in c)
    ]
    assert len(writes) == 1
    copies = [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[3] == f"{name}:{GIT_GUEST_HOST_CONFIG}"
    ]
    assert copies == [
        ["copy", "-q", str(host_gitconfig), f"{name}:{GIT_GUEST_HOST_CONFIG}"]
    ]


def test_start_reapplies_claude_trust_after_config_copy(
    tmp_path, fake_msb, monkeypatch
):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    """The start command merges trust after copying ~/.claude.json."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude.json").write_text("{}")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["start", name] in fake_msb["calls"]
    calls = fake_msb["calls"]
    copy_index = next(
        i
        for i, c in enumerate(calls)
        if c[0] == "copy" and c[-1] == f"{name}:/root/.claude.json"
    )
    trust_index = next(
        i
        for i, c in enumerate(calls)
        if c[0] == "exec" and any("hasTrustDialogAccepted" in a for a in c)
    )
    assert copy_index < trust_index


def test_start_runs_maki_trust_when_maki_is_selected(tmp_path, fake_msb, monkeypatch):
    """The start command trusts the work folders when maki is selected."""
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    home = tmp_path / "home"
    (home / ".local" / "state" / "maki" / "auth").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["maki"]\n')
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    trust_calls = [
        call
        for call in fake_msb["calls"]
        if call[0] == "exec" and any("maki trust add" in arg for arg in call)
    ]
    assert len(trust_calls) == 1
    assert "/workspace" in trust_calls[0]


def _select_only_maki(workspace: Path) -> None:
    """Write a project config that selects only the Maki harness."""
    config_dir = workspace / ".agent-circus"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["maki"]\n')


def test_up_reuses_running_sandbox_with_maki_trust(tmp_path, fake_msb, monkeypatch):
    """The reused-sandbox path runs the Maki trust command once."""
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    home = tmp_path / "home"
    (home / ".local" / "state" / "maki" / "auth").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _select_only_maki(tmp_path)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    trust_calls = [
        call
        for call in fake_msb["calls"]
        if call[0] == "exec" and any("maki trust add" in arg for arg in call)
    ]
    assert len(trust_calls) == 1
    assert "/workspace" in trust_calls[0]
    assert not [call for call in fake_msb["calls"] if call[0] in ("run", "start")]


def test_up_starts_stopped_sandbox_with_maki_trust(tmp_path, fake_msb, monkeypatch):
    """The stopped-sandbox path runs the Maki trust command once."""
    name = existing_workspace_project(fake_msb, tmp_path, status="Stopped")
    home = tmp_path / "home"
    (home / ".local" / "state" / "maki" / "auth").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _select_only_maki(tmp_path)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert ["start", name] in fake_msb["calls"]
    trust_calls = [
        call
        for call in fake_msb["calls"]
        if call[0] == "exec" and any("maki trust add" in arg for arg in call)
    ]
    assert len(trust_calls) == 1
    assert "/workspace" in trust_calls[0]


def test_up_copies_symlinked_gitconfig_target(tmp_path, fake_msb, monkeypatch):
    home = _enable_git(tmp_path)
    monkeypatch.setenv("HOME", home)
    target = Path(home) / "store" / "gitconfig"
    target.parent.mkdir(parents=True)
    target.write_text("[user]\n\temail = host@example.com\n")
    (Path(home) / ".gitconfig").symlink_to(target)
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    copies = [
        c
        for c in fake_msb["calls"]
        if c[0] == "copy" and c[3] == f"{name}:{GIT_GUEST_HOST_CONFIG}"
    ]
    assert copies == [
        ["copy", "-q", str(target.resolve()), f"{name}:{GIT_GUEST_HOST_CONFIG}"]
    ]


def test_up_publishes_configured_port_forwards(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[port_forwards]]\n"
        b"container_port = 8000\n\n"
        b"[[port_forwards]]\n"
        b'guest_port = 8080\nhost_port = 18080\nhost = "0.0.0.0"\nprotocol = "udp"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    ports = [(p[0], p[1], p[2], p[3]) for p in boots[0]["ports"]]
    assert ("127.0.0.1", 8000, 8000, "tcp") in ports
    assert ("0.0.0.0", 18080, 8080, "udp") in ports


def test_up_fails_when_configured_port_is_already_bound(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[port_forwards]]\ncontainer_port = 8000\n"
    )
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    try:
        host_port = blocker.getsockname()[1]
        (config_dir / "config.toml").write_bytes(
            f"[[port_forwards]]\ncontainer_port = 8000\nhost_port = {host_port}\n".encode()
        )
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
        assert result.exit_code == 1
        assert "already bound" in result.stderr
        assert not [c for c in fake_msb["calls"] if c[0] == "run"]
    finally:
        blocker.close()


def test_up_skips_port_check_when_reusing_running_sandbox(tmp_path, fake_msb):
    """A running sandbox holds its own forwarded ports; the probe must not fail."""
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    try:
        host_port = blocker.getsockname()[1]
        (config_dir / "config.toml").write_bytes(
            f"[[port_forwards]]\ncontainer_port = 8000\nhost_port = {host_port}\n".encode()
        )
        fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
        assert result.exit_code == 0
    finally:
        blocker.close()


def test_up_warns_on_port_drift_for_existing_sandbox(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[port_forwards]]\ncontainer_port = 8000\n"
    )
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    # The sandbox was created with a different mapping than configured now.
    fake_msb["inspect_json"] = project_inspect(
        tmp_path,
        network={
            "ports": [
                {
                    "guest_port": 9000,
                    "host_bind": "127.0.0.1",
                    "host_port": 9000,
                    "protocol": "tcp",
                }
            ]
        },
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Port forwards" in result.output
    assert "differ" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_does_not_warn_when_port_forwards_match(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[port_forwards]]\ncontainer_port = 8000\n"
    )
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = project_inspect(
        tmp_path,
        network={
            "ports": [
                {
                    "guest_port": 8000,
                    "host_bind": "127.0.0.1",
                    "host_port": 8000,
                    "protocol": "tcp",
                }
            ]
        },
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" not in result.output


def disk_inspect(tmp_path: Path) -> str:
    """A classifiable project inspect payload with a 10G docker disk."""
    return json.dumps(
        {
            "config": {
                "spec": {
                    "root_disk": {"kind": "managed", "size_mib": 4096},
                    "mounts": [
                        {
                            "type": "Bind",
                            "host": str(tmp_path),
                            "guest": "/workspace",
                        },
                        {
                            "type": "Owned",
                            "guest": "/var/lib/docker",
                            "storage": {"kind": "disk", "capacity_mib": 10240},
                            "options": {"readonly": False, "noexec": False},
                        },
                    ],
                }
            }
        }
    )


def named_volumes_inspect(tmp_path: Path, mounted: list[tuple[str, str]]) -> str:
    """Build an inspect payload with named volumes as ``(guest, name)`` pairs."""
    mounts: list[dict] = [
        {"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}
    ]
    for guest, name in mounted:
        mounts.append({"type": "Named", "guest": guest, "name": name})
    return json.dumps(
        {
            "config": {
                "spec": {
                    "root_disk": {"kind": "managed", "size_mib": 4096},
                    "mounts": mounts,
                }
            }
        }
    )


def _enable_data_store(
    tmp_path: Path, name: str = "hermes-home", mount_path: str = "/var/lib/hermes"
) -> None:
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(
        f"[[data_stores]]\nname = {name!r}\n"
        f'mount_path = {mount_path!r}\nsize = "10G"\n'.encode()
    )


def test_up_warns_on_missing_data_store(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _enable_data_store(tmp_path)
    fake_msb["list_output"] = json.dumps(
        [{"name": sandbox_name_for_workspace(tmp_path), "status": "Running"}]
    )
    fake_msb["inspect_json"] = named_volumes_inspect(tmp_path, [])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "data store hermes-home is not mounted at /var/lib/hermes" in result.output
    assert "agent-circus rm -f && agent-circus up" in result.output
    assert "data stores are kept" in result.output


def test_up_warns_on_stale_data_store_volume(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = named_volumes_inspect(
        tmp_path, [("/var/lib/old", f"{name}.data.old")]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert (
        f"the sandbox still mounts the data store volume {name}.data.old, "
        "which is not configured" in result.output
    )
    assert "agent-circus rm -f && agent-circus up" in result.output
    assert "data stores are kept" in result.output


def test_up_warns_on_changed_data_store_mount_path(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    _enable_data_store(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = named_volumes_inspect(
        tmp_path, [("/var/lib/old", f"{name}.data.hermes-home")]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "data store hermes-home is not mounted at /var/lib/hermes" in result.output
    assert "agent-circus rm -f && agent-circus up" in result.output


def test_up_does_not_warn_without_data_stores(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = named_volumes_inspect(tmp_path, [])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" not in result.output


def test_up_warns_on_disk_drift_for_existing_sandbox(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    _enable_docker(tmp_path, size="20G")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    # The sandbox was created with a 10G docker disk; the config now asks
    # for 20G. Disks are creation-time only, so this must warn.
    fake_msb["inspect_json"] = disk_inspect(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Disk settings" in result.output
    assert "differ" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_does_not_warn_when_disk_settings_match(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    _enable_docker(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = disk_inspect(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" not in result.output


def test_up_warns_when_docker_disk_is_absent(tmp_path, fake_msb):
    """A classifiable sandbox without the configured docker disk warns.

    Ownership classification guarantees recognized bind mounts, so the
    disk check can no longer mistake a missing docker disk for an
    unreadable inspect output: the absence is real drift.
    """
    name = sandbox_name_for_workspace(tmp_path)
    _enable_docker(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = project_inspect(tmp_path, unrelated=1)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" in result.output


def test_up_boots_with_git_worktree_mirror_mount(tmp_path, fake_msb, monkeypatch):
    """The mirror adds a second --volume of the workspace at its host path."""
    # Hermetic $HOME so existing agent config directories on the host
    # (~/.claude, ~/.codex) cannot add volumes to the assertion below.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    boot = boots[0]
    assert boot["name"] == name
    # The mirror adds a second share of the workspace at its host path.
    assert boot["mounts"] == [
        (str(tmp_path), "/workspace", False),
        (str(tmp_path), str(tmp_path), False),
        (
            str(tmp_path / "xdg-data/agent-circus/system-skills/.agents/skills"),
            "/root/.agents/skills",
            True,
        ),
        (
            str(tmp_path / "xdg-data/agent-circus/system-skills/.agents/skills"),
            "/etc/claude-code/.claude/skills",
            True,
        ),
    ]


def test_up_uses_host_path_workdir_with_mirror(tmp_path, fake_msb, monkeypatch):
    """With the mirror on, the agent starts at the workspace host path."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["gateway"].boot_calls[0]["workdir"] == str(tmp_path)


def test_up_writes_pi_trust_for_mirror_path(tmp_path, fake_msb, monkeypatch):
    """With the mirror on, /workspace and the host path are both pre-trusted."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    trust_calls = [
        c for c in fake_msb["calls"] if c[0] == "exec" and "trust.json" in c[-1]
    ]
    assert len(trust_calls) == 1
    script = trust_calls[0][-1]
    # /workspace stays trusted: ACP clients pass it as the session cwd.
    assert f'{{"/workspace": true, "{tmp_path}": true}}' in script


def test_up_keeps_explicit_workdir_with_mirror(tmp_path, fake_msb, monkeypatch):
    """An explicit [agent] workdir wins over the mirror host path."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[git]\nworktree_mirror = true\n[agent]\nworkdir = "/workspace"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["gateway"].boot_calls[0]["workdir"] == "/workspace"


def test_up_warns_on_mount_drift_for_existing_sandbox(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    """Flag enabled after creation: the mount is missing and must warn."""
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    # Persisted config has the workspace mount but no mirror bind mount
    # at the host path.
    fake_msb["inspect_json"] = project_inspect(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "worktree_mirror" in result.output
    assert "rm -f" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_does_not_warn_on_mount_drift_when_mirror_mounted(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = json.dumps(
        {
            "config": {
                "volumes": [
                    {
                        "type": "Bind",
                        "host": str(tmp_path),
                        "guest": "/workspace",
                    },
                    {
                        "type": "Bind",
                        "host": str(tmp_path),
                        "guest": str(tmp_path),
                    },
                ]
            }
        }
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "worktree_mirror" not in result.output


def test_up_mounts_additional_dirs(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (tmp_path / "shared-libs").mkdir()
    (tmp_path / "other-project").mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[additional_dirs]]\n"
        b'path = "'
        + str(tmp_path / "shared-libs").encode()
        + b'"\nreadonly = true\n\n[[additional_dirs]]\n'
        b'path = "' + str(tmp_path / "other-project").encode() + b'"\nname = "other"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    mounts = fake_msb["gateway"].boot_calls[0]["mounts"]
    assert (str(tmp_path / "shared-libs"), "/workspaces/shared-libs", True) in mounts
    assert (str(tmp_path / "other-project"), "/workspaces/other", False) in mounts


def test_up_fails_when_additional_dir_does_not_exist(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[[additional_dirs]]\npath = "' + str(tmp_path / "missing").encode() + b'"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "does not exist on the host" in result.output
    assert not [c for c in FakeInvoker.behavior.get("calls", []) if c[0] == "run"]


def test_up_fails_when_additional_dir_is_a_file(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (tmp_path / "afile").write_text("x")
    (config_dir / "config.toml").write_bytes(
        b'[[additional_dirs]]\npath = "' + str(tmp_path / "afile").encode() + b'"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "exists but is not a directory" in result.output


def test_up_reports_mount_collision_as_clean_error(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[msb.mounts]\n"." = "/workspace"\n'
        b'"/srv/data" = "/workspaces/shared-libs"\n'
        b'[[additional_dirs]]\npath = "/home/user/shared-libs"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "conflicts with the existing mount" in result.output
    assert not [c for c in FakeInvoker.behavior.get("calls", []) if c[0] == "run"]


def test_up_probes_dockerd_when_reusing_running_sandbox(tmp_path, fake_msb):
    """The reuse path probes dockerd when docker is enabled."""
    name = sandbox_name_for_workspace(tmp_path)
    _enable_docker(tmp_path)
    fake_msb["list_output"] = json.dumps(
        [{"name": name, "status": "Running", "id": "abc"}]
    )
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    probe_calls = [
        c for c in fake_msb["calls"] if c[0] == "exec" and c[-2:] == ["docker", "info"]
    ]
    assert probe_calls == [["exec", name, "--", "docker", "info"]]
    assert any("dockerd is ready" in message for message in debug_messages(records))


def test_probe_dockerd_logs_the_wait_before_the_first_attempt(tmp_path, fake_msb):
    """The probe can wait up to ~30 s; silence reads as a hang."""
    _enable_docker(tmp_path)
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    messages = [r.getMessage() for r in records]
    assert any("Waiting for dockerd" in m for m in messages)
    # The wait message carries the budget, so a long wait is explained.
    wait_line = next(m for m in messages if "Waiting for dockerd" in m)
    assert "2 s" in wait_line  # 1 attempt * 1.5 s in the fake, rounded
    assert "or more" in wait_line  # the exec time adds on top


def test_probe_dockerd_skips_the_wait_when_the_first_attempt_answers(
    tmp_path, fake_msb
):
    """A ready dockerd never prints the wait warning path's failure."""
    _enable_docker(tmp_path)
    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    messages = debug_messages(records)
    assert not any("dockerd did not become ready" in m for m in messages)


def test_up_logs_debug_when_dockerd_never_becomes_ready(tmp_path, fake_msb):
    """The dockerd-not-ready failure is a debug log, not user output."""
    _enable_docker(tmp_path)
    fake_msb["dockerd_ready"] = False
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "dockerd did not become ready" not in result.output

    with capture_cli_debug_records() as records:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    messages = debug_messages(records)
    assert any("dockerd did not become ready" in message for message in messages)
    assert any("permission denied" in message for message in messages)


def test_dockerd_probe_uses_plain_exec_without_no_tty(tmp_path, fake_msb):
    """The probe matches the manually verified invocation (no --no-tty)."""
    _enable_docker(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    probe_calls = [
        c for c in fake_msb["calls"] if c[0] == "exec" and c[-2:] == ["docker", "info"]
    ]
    assert probe_calls == [
        ["exec", sandbox_name_for_workspace(tmp_path), "--", "docker", "info"]
    ]


def test_stop_and_start_use_workspace_sandbox(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Stopped")
    name = sandbox_name_for_workspace(tmp_path)
    assert runner.invoke(app, ["stop", "--workspace", str(tmp_path)]).exit_code == 0
    assert ["stop", name] in fake_msb["calls"]
    assert runner.invoke(app, ["start", "--workspace", str(tmp_path)]).exit_code == 0
    assert ["start", name] in fake_msb["calls"]


def foreign_workspace_inspect() -> str:
    """Inspect payload recording a sandbox from another workspace."""
    return json.dumps(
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
    )


MUTATING_MSB_COMMANDS = frozenset({"run", "start", "stop", "remove", "exec", "copy"})


def mutating_calls(behavior: dict) -> list:
    """Return every recorded fake-invoker call that changes VM state."""
    return [c for c in behavior.get("calls", []) if c and c[0] in MUTATING_MSB_COMMANDS]


def test_up_stops_on_workspace_conflict(tmp_path, fake_msb):
    """A conflict runs no environment, port, image, or setup steps."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = foreign_workspace_inspect()
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    # Only the read-only discovery calls ran; nothing mutated the VM or
    # prepared the guest.
    assert [c[0] for c in fake_msb["calls"] if c[0] != "list"] == ["inspect"] or [
        c[0] for c in fake_msb["calls"]
    ] == ["list", "inspect"]
    assert not mutating_calls(fake_msb)
    assert not fake_msb["host_calls"]


def test_start_stops_on_workspace_conflict(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])
    fake_msb["inspect_json"] = foreign_workspace_inspect()
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    assert not mutating_calls(fake_msb)


def test_stop_stops_on_workspace_conflict(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = foreign_workspace_inspect()
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    assert not mutating_calls(fake_msb)


def test_lifecycle_missing_sandbox_error_is_distinct_from_conflict(tmp_path, fake_msb):
    """Without a sandbox, start and stop report the missing-sandbox error."""
    fake_msb["list_output"] = json.dumps([])
    for command in ("start", "stop"):
        result = runner.invoke(app, [command, "--workspace", str(tmp_path)])
        assert result.exit_code == 1
        assert "has no sandbox" in result.output
        assert "belongs to workspace" not in result.output
        assert not mutating_calls(fake_msb)


def test_up_creates_sandbox_when_none_exists(tmp_path, fake_msb):
    """Creation stays allowed: a missing sandbox is not a conflict."""
    fake_msb["list_output"] = json.dumps([])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert [c[0] for c in fake_msb["calls"] if c[0] == "run"] == ["run"]


def test_explicit_project_name_uses_named_sandbox(tmp_path, fake_msb):
    """A second workspace with its own [project] name succeeds.

    Two directories named alike conflict by default; setting
    ``project.name = "personal-learning"`` points this workspace at its
    own sandbox ``agents-personal-learning``.
    """
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[project]\nname = "personal-learning"\n')
    fake_msb["list_output"] = json.dumps(
        [{"name": "agents-personal-learning", "status": "Running"}]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    # The running sandbox of the named project is reused, not re-created.
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_boots_without_init_when_none(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[msb.sandbox]\ninit = "none"\n')
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert boots and boots[0]["init"] is None


def test_up_passes_docker_stop_timeout_env(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[msb.sandbox]\nstop_timeout = 60\ndocker_stop_timeout = 30\n"
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boot = fake_msb["gateway"].boot_calls[0]
    assert boot["env"]["CIRCUS_DOCKERD_SHUTDOWN_TIMEOUT"] == "30"


def test_stop_shuts_down_s6_sandbox_via_init(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"✓ Stopped project {name.removeprefix('agents-')}" in result.output
    assert [c for c in fake_msb["calls"] if c[-3:] == ["sh", "-c", "kill -TERM 1"]]
    assert not [c for c in fake_msb["calls"] if c[0] == "stop"]
    # The PID 1 probe runs before any poll list: no extra msb list
    # between the target resolution and the probe.
    probe_index = next(
        i for i, c in enumerate(fake_msb["calls"]) if c[-2:] == ["cat", "/proc/1/comm"]
    )
    lists_before_probe = [c for c in fake_msb["calls"][:probe_index] if c[0] == "list"]
    assert len(lists_before_probe) == 1  # only the target resolution's list


def test_stop_forces_when_s6_shutdown_times_out(tmp_path, fake_msb, monkeypatch):
    """The s6 workaround polls the gateway's list, then forces the stop."""
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[msb.sandbox]\nstop_timeout = 2\ndocker_stop_timeout = 1\n"
    )
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    clock = {"now": 0.0}

    def fake_monotonic():
        clock["now"] += 1.0
        return clock["now"]

    monkeypatch.setattr(cli_module, "_monotonic", fake_monotonic)
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["stop", "--force", name] in fake_msb["calls"]
    assert "did not stop within" in result.output


def test_stop_uses_plain_msb_stop_without_s6(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["stop", name] in fake_msb["calls"]
    assert not [c for c in fake_msb["calls"] if c[-3:] == ["sh", "-c", "kill -TERM 1"]]


def test_stop_skips_probe_when_init_none(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[msb.sandbox]\ninit = "none"\n')
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["stop", name] in fake_msb["calls"]
    assert not [c for c in fake_msb["calls"] if c[-2:] == ["cat", "/proc/1/comm"]]


def test_stop_stops_through_the_gateway(tmp_path, fake_msb):
    """Without s6 as PID 1, the stop is one graceful gateway call."""
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)

    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert f"✓ Stopped project {name.removeprefix('agents-')}" in result.output
    gateway = fake_msb["gateway"]
    assert gateway.stop_calls == [(name, {"force": False})]
    # The graceful stop argv the gateway fake replayed is the only one.
    assert [c for c in fake_msb["calls"] if c[0] == "stop"] == [["stop", name]]
    # The PID 1 probe runs through the gateway exec (Phase 4), not the
    # binary invoker.
    assert ["cat", "/proc/1/comm"] in gateway.exec_calls


def project_inspect(tmp_path: Path, **config: object) -> str:
    """Build a classifiable project inspect payload with extra config keys."""
    base: dict = {
        "spec": {
            "mounts": [{"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}]
        }
    }
    base.update(config)
    return json.dumps({"config": base})


def existing_workspace_project(
    behavior: dict, tmp_path: Path, status: str = "Stopped"
) -> str:
    """Make the fake msb report the workspace's own project sandbox."""
    name = sandbox_name_for_workspace(tmp_path)
    behavior["list_output"] = json.dumps([{"name": name, "status": status}])
    behavior["inspect_json"] = json.dumps(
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
    return name


def test_destroy_forces_removal_with_confirmation(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["destroy", "--workspace", str(tmp_path)], input="y\n")
    assert result.exit_code == 0
    assert ["remove", "--force", name] in fake_msb["calls"]
    assert f"✓ Destroyed project {name.removeprefix('agents-')}" in result.output


def test_destroy_stops_running_s6_sandbox_before_removal(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path, status="Running")
    running = json.dumps([{"name": name, "status": "Running"}])
    stopped = json.dumps([{"name": name, "status": "Stopped"}])
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [running, running, stopped]

    result = runner.invoke(app, ["destroy", "-f", "--workspace", str(tmp_path)])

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


def test_destroy_aborted_prompt_runs_no_clean_stop(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    fake_msb["pid1"] = "s6-svscan\n"

    result = runner.invoke(app, ["destroy", "--workspace", str(tmp_path)], input="n\n")

    assert result.exit_code == 0
    assert "Aborted." in result.output
    calls = fake_msb["calls"]
    assert not [c for c in calls if c[0] in ("exec", "stop", "remove")]


def test_stop_does_not_use_a_time_limit(tmp_path, fake_msb, monkeypatch):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]

    async def fail_wait_for(*args, **kwargs):
        raise AssertionError("stop must not use asyncio.wait_for")

    monkeypatch.setattr(cli_module.asyncio, "wait_for", fail_wait_for)

    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert any(c[-3:] == ["sh", "-c", "kill -TERM 1"] for c in calls)
    assert ["stop", name] not in calls


def test_destroy_aborts_without_confirmation(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["destroy", "--workspace", str(tmp_path)], input="n\n")
    assert result.exit_code == 0
    assert "Aborted." in result.output
    assert "calls" not in fake_msb or not [
        c for c in fake_msb["calls"] if c[0] == "remove"
    ]


def test_destroy_force_skips_prompt(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["destroy", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["remove", "--force", name] in fake_msb["calls"]


def test_destroy_removes_through_the_gateway(tmp_path, fake_msb):
    """The destroy runs through gateway.remove(force=True)."""
    name = existing_workspace_project(fake_msb, tmp_path)

    result = runner.invoke(app, ["destroy", "-f", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    gateway = fake_msb["gateway"]
    assert gateway.remove_calls == [(name, {"force": True})]
    assert [c for c in fake_msb["calls"] if c[0] == "remove"] == [
        ["remove", "--force", name]
    ]


def test_destroy_stops_on_workspace_conflict(tmp_path, fake_msb):
    """A moved workspace does not destroy the sandbox left behind."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Stopped"}])
    fake_msb["inspect_json"] = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [
                        {"type": "Bind", "host": "/elsewhere/x", "guest": "/workspace"}
                    ]
                }
            }
        }
    )
    result = runner.invoke(app, ["destroy", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "remove"]


def test_destroy_keeps_docker_volume_by_default(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)
    vol = sandbox_name_for_workspace(tmp_path) + "-docker"
    fake_msb["volume_list"] = json.dumps(
        [{"name": vol, "kind": "disk", "capacity_bytes": 10737418240}]
    )
    result = runner.invoke(app, ["destroy", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Kept docker volume" in result.output
    assert "10G" in result.output
    assert not [c for c in fake_msb["calls"] if c[:2] == ["volume", "remove"]]


def test_destroy_volumes_deletes_docker_volume(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path)
    vol = name + "-docker"
    fake_msb["volume_list"] = json.dumps(
        [{"name": vol, "kind": "disk", "capacity_bytes": 10737418240}]
    )
    result = runner.invoke(
        app, ["destroy", "-f", "--volumes", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert ["volume", "remove", vol] in fake_msb["calls"]
    assert "✓ Deleted docker volume" in result.output
    calls = fake_msb["calls"]
    assert calls.index(["remove", "--force", name]) < calls.index(
        ["volume", "remove", vol]
    )


def test_destroy_volumes_prompt_names_volume(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)
    vol = sandbox_name_for_workspace(tmp_path) + "-docker"
    fake_msb["volume_list"] = json.dumps(
        [{"name": vol, "kind": "disk", "capacity_bytes": 10737418240}]
    )
    result = runner.invoke(
        app, ["destroy", "--volumes", "--workspace", str(tmp_path)], input="n\n"
    )
    assert result.exit_code == 0
    assert "delete docker volume" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "remove"]


def test_destroy_without_docker_volume_prints_nothing_extra(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path)
    fake_msb["volume_list"] = "[]"
    result = runner.invoke(app, ["destroy", "-f", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "docker volume" not in result.output


def test_up_writes_pi_trust_for_workdir_and_additional_dirs(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (tmp_path / "shared-libs").mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[git]\nworktree_mirror = false\n"
        b"[[additional_dirs]]\n"
        b'path = "' + str(tmp_path / "shared-libs").encode() + b'"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    trust_calls = [
        c for c in fake_msb["calls"] if c[0] == "exec" and "trust.json" in c[-1]
    ]
    assert len(trust_calls) == 1
    script = trust_calls[0][-1]
    assert '{"/workspace": true, "/workspaces/shared-libs": true}' in script


def test_up_trusts_workspace_guest_path_with_explicit_workdir(tmp_path, fake_msb):
    """ACP clients use the workspace guest path even with a custom workdir."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[git]\nworktree_mirror = false\n[agent]\nworkdir = "/workspace/repo"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    trust_calls = [
        c for c in fake_msb["calls"] if c[0] == "exec" and "trust.json" in c[-1]
    ]
    assert len(trust_calls) == 1
    script = trust_calls[0][-1]
    assert '{"/workspace": true, "/workspace/repo": true}' in script


def test_up_writes_pi_trust_when_reusing_running_sandbox(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert [c for c in fake_msb["calls"] if c[0] == "exec" and "trust.json" in c[-1]]


def test_up_survives_pi_trust_write_failure(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["trust_fail"] = True
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "pre-trust" in result.output


def _enable_ssh(tmp_path: Path, extra: str = "") -> None:
    """Write a config that opts into SSH agent forwarding."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(f"[ssh]\n{extra}".encode())


@pytest.fixture
def ssh_environ(monkeypatch):
    """Provide a real host agent socket and short runtime dir; return the socket."""
    import os as _os
    import tempfile as _tempfile

    sock_dir = _tempfile.mkdtemp(prefix="msbc-sock-")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(_os.path.join(sock_dir, "agent.sock"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", _tempfile.mkdtemp(prefix="msbc-rt-"))
    monkeypatch.setenv("SSH_AUTH_SOCK", _os.path.join(sock_dir, "agent.sock"))
    yield sock
    sock.close()


def test_up_with_ssh_boots_with_vsock_route_and_env(tmp_path, fake_msb, ssh_environ):
    _enable_ssh(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    boot = boots[0]
    link = agent_link_path()
    assert boot["vsock"] == {str(link): 22022}
    assert boot["env"] == {
        "UV_PROJECT_ENVIRONMENT": UV_PROJECT_ENVIRONMENT_DEFAULT,
        # From the [env] table of the selected claude-code harness.
        "NODE_OPTIONS": "--max-old-space-size=4096",
        "CIRCUS_DOCKERD_SHUTDOWN_TIMEOUT": "20",
        "SSH_AUTH_SOCK": "/run/ssh-agent.sock",
        "CIRCUS_SSH_AGENT_VSOCK_PORT": "22022",
    }
    # msb rejects --env values with the reserved MSB_ prefix.
    assert not any(key.startswith("MSB_") for key in boot["env"])


def test_up_with_ssh_fails_without_agent(tmp_path, fake_msb, monkeypatch):
    _enable_ssh(tmp_path)
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "SSH_AUTH_SOCK" in result.output
    assert not [c for c in fake_msb.get("calls", []) if c[0] == "run"]


def test_up_without_ssh_has_no_vsock_route(tmp_path, fake_msb, ssh_environ):
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    assert boots[0]["vsock"] is None
    assert "CIRCUS_SSH_AGENT_VSOCK_PORT" not in boots[0]["env"]


def test_up_with_ssh_warns_when_agent_unreachable(tmp_path, fake_msb, ssh_environ):
    _enable_ssh(tmp_path)
    fake_msb["ssh_add_rc"] = 2
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Cannot reach the forwarded SSH agent" in result.output
    assert "re-create it" in result.output


def test_up_with_ssh_retries_until_bridge_is_up(tmp_path, fake_msb, ssh_environ):
    _enable_ssh(tmp_path)
    fake_msb["ssh_add_rcs"] = [2, 2, 0]
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Cannot reach the forwarded SSH agent" not in result.output
    probes = [c for c in fake_msb["calls"] if c[0] == "exec" and "ssh-add" in c]
    assert len(probes) == 3


def test_up_with_ssh_gives_up_after_probe_budget(
    tmp_path, fake_msb, ssh_environ, monkeypatch
):
    monkeypatch.setattr(cli_module, "SSH_AGENT_PROBE_ATTEMPTS", 3)
    _enable_ssh(tmp_path)
    fake_msb["ssh_add_rc"] = 2
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert "Cannot reach the forwarded SSH agent" in result.output
    probes = [c for c in fake_msb["calls"] if c[0] == "exec" and "ssh-add" in c]
    assert len(probes) == 3


def test_up_with_ssh_does_not_retry_when_agent_has_no_keys(
    tmp_path, fake_msb, ssh_environ
):
    _enable_ssh(tmp_path)
    fake_msb["ssh_add_rc"] = 1
    runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    probes = [c for c in fake_msb["calls"] if c[0] == "exec" and "ssh-add" in c]
    assert len(probes) == 1


def test_up_with_ssh_logs_debug_when_agent_has_no_keys(
    tmp_path, fake_msb, ssh_environ, monkeypatch
):
    _enable_ssh(tmp_path)
    fake_msb["ssh_add_rc"] = 1

    class _RecordingLogger:
        """Captures (level, message) pairs for every log call."""

        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def _log(self, level: str, msg: str, *args: object) -> None:
            self.calls.append((level, msg % args if args else msg))

        def debug(self, msg: str, *args: object) -> None:
            self._log("DEBUG", msg, *args)

        def info(self, msg: str, *args: object) -> None:
            self._log("INFO", msg, *args)

        def warning(self, msg: str, *args: object) -> None:
            self._log("WARNING", msg, *args)

        def error(self, msg: str, *args: object) -> None:
            self._log("ERROR", msg, *args)

    recorder = _RecordingLogger()
    monkeypatch.setattr(cli_module, "logger", recorder)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "has no keys" not in result.output
    expected = (
        "The forwarded SSH agent in "
        f"{sandbox_name_for_workspace(tmp_path)} has no keys; add one "
        "on the host with: ssh-add"
    )
    assert ("DEBUG", expected) in recorder.calls


def test_up_with_ssh_copies_config_files(tmp_path, fake_msb, ssh_environ):
    ssh_dir = tmp_path / "host-ssh"
    ssh_dir.mkdir()
    config_file = ssh_dir / "config"
    config_file.write_text("Host github.com\n")
    _enable_ssh(tmp_path, extra=f'config_path = "{config_file}"\n')
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    copy_calls = [
        c for c in fake_msb["calls"] if c[0] == "copy" and "/root/.ssh/" in c[-1]
    ]
    assert [f"{name}:/root/.ssh/config"] == [c[-1] for c in copy_calls]
    chmod_calls = [
        c
        for c in fake_msb["calls"]
        if c[0] == "exec" and c[-3:] == ["chmod", "600", "/root/.ssh/config"]
    ]
    assert chmod_calls


def test_up_with_ssh_skips_missing_config_file(tmp_path, fake_msb, ssh_environ):
    _enable_ssh(tmp_path, extra=f'config_path = "{tmp_path}/missing"')
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [
        c for c in fake_msb["calls"] if c[0] == "copy" and "/root/.ssh/" in c[-1]
    ]


def test_up_with_ssh_copies_symlinked_config_target(tmp_path, fake_msb, ssh_environ):
    ssh_dir = tmp_path / "host-ssh"
    ssh_dir.mkdir()
    target = tmp_path / "store" / "ssh-config"
    target.parent.mkdir(parents=True)
    target.write_text("Host github.com\n")
    link = ssh_dir / "config"
    link.symlink_to(target)
    _enable_ssh(tmp_path, extra=f'config_path = "{link}"\n')
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    copy_calls = [
        c for c in fake_msb["calls"] if c[0] == "copy" and "/root/.ssh/" in c[-1]
    ]
    assert [f"{name}:/root/.ssh/config"] == [c[-1] for c in copy_calls]
    assert copy_calls[0][2] == str(target.resolve())


def _enable_hosts(tmp_path: Path, hosts_text: str = "") -> Path:
    """Write a hosts file and a config forwarding selected entries from it.

    :returns: The hosts file path.
    """
    hosts_file = tmp_path / "test-hosts"
    hosts_file.write_text(hosts_text)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(
        f'[hosts]\npatterns = ["*.test.local"]\nfile = "{hosts_file}"\n'.encode()
    )
    return hosts_file


HOSTS_TEXT = (
    "127.0.0.1 localhost\n"
    "10.1.2.3 myserver.test.local alias.test.local\n"
    "10.1.2.4 other.corp.internal\n"
)


def test_up_with_hosts_writes_matching_entries(tmp_path, fake_msb):
    _enable_hosts(tmp_path, HOSTS_TEXT)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    execs = [c for c in fake_msb["calls"] if c[0] == "exec"]
    writes = [c for c in execs if "BEGIN agent-circus hosts" in c[-3]]
    assert len(writes) == 1
    assert "10.1.2.3 myserver.test.local alias.test.local" in writes[0][-1]
    assert "10.1.2.4 other.corp.internal" not in writes[0][-1]


def test_up_without_hosts_does_not_touch_etc_hosts(tmp_path, fake_msb):
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [
        c for c in fake_msb["calls"] if any("BEGIN agent-circus hosts" in a for a in c)
    ]


def test_up_with_hosts_warns_on_write_failure(tmp_path, fake_msb):
    _enable_hosts(tmp_path, HOSTS_TEXT)
    fake_msb["hosts_rc"] = 1
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Could not update /etc/hosts" in result.output


def test_start_refreshes_host_entries(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    _enable_hosts(tmp_path, HOSTS_TEXT)
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    writes = [
        c
        for c in fake_msb["calls"]
        if c[0] == "exec" and "BEGIN agent-circus hosts" in c[-3]
    ]
    assert ["start", name] in fake_msb["calls"]
    assert len(writes) == 1
    assert "10.1.2.3 myserver.test.local" in writes[0][-1]


def test_up_warns_about_missing_worktrees(tmp_path, fake_msb):
    (tmp_path / ".git" / "worktrees" / "feature").mkdir(parents=True)
    (tmp_path / ".git" / "worktrees" / "feature" / "gitdir").write_text(
        f"{tmp_path / 'feature' / '.git'}\n"
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "do not exist on the host" in result.output
    assert str(tmp_path / "feature") in result.output


def test_up_does_not_warn_without_missing_worktrees(tmp_path, fake_msb):
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "do not exist on the host" not in result.output


def test_destroy_warns_about_missing_worktrees_before_prompt(tmp_path, fake_msb):
    (tmp_path / ".git" / "worktrees" / "feature").mkdir(parents=True)
    (tmp_path / ".git" / "worktrees" / "feature" / "gitdir").write_text(
        f"{tmp_path / 'feature' / '.git'}\n"
    )
    existing_workspace_project(fake_msb, tmp_path)
    result = runner.invoke(app, ["destroy", "--workspace", str(tmp_path)], input="n\n")
    assert result.exit_code == 0
    assert "lost with the sandbox" in result.output
    assert not [c for c in fake_msb.get("calls", []) if c[0] == "remove"]


def test_up_creates_sandbox_worktrees_dir(tmp_path, fake_msb):
    (tmp_path / ".git").mkdir()
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert (tmp_path / ".agent-circus" / "worktrees" / ".gitignore").exists()


def test_up_warns_when_sandbox_worktrees_exist_without_mirror(tmp_path, fake_msb):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".agent-circus" / "worktrees" / "x").mkdir(parents=True)
    config_dir = tmp_path / ".agent-circus"
    (config_dir / "config.toml").write_text("[git]\nworktree_mirror = false\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "worktree_mirror is off" in result.output


def test_up_does_not_warn_about_sandbox_worktrees_with_mirror(tmp_path, fake_msb):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".agent-circus" / "worktrees" / "x").mkdir(parents=True)
    config_dir = tmp_path / ".agent-circus"
    (config_dir / "config.toml").write_text("[git]\nworktree_mirror = true\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "worktree_mirror is off" not in result.output


def test_up_installs_git_wrapper(tmp_path, fake_msb):
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    installs = [
        c for c in fake_msb["calls"] if c[0] == "exec" and GIT_WRAPPER_GUEST_PATH in c
    ]
    assert len(installs) == 1


def test_start_installs_git_wrapper(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert ["start", name] in fake_msb["calls"]
    installs = [
        c for c in fake_msb["calls"] if c[0] == "exec" and GIT_WRAPPER_GUEST_PATH in c
    ]
    assert len(installs) == 1


def test_up_continues_when_git_wrapper_install_fails(tmp_path, fake_msb):
    fake_msb["git_wrapper_rc"] = 1
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "git wrapper" in result.output


def _installed_git_wrapper(calls: list[list[str]]) -> str:
    """Return the script content of the single git wrapper install call."""
    (install,) = [c for c in calls if c[0] == "exec" and GIT_WRAPPER_GUEST_PATH in c]
    return install[install.index(GIT_WRAPPER_GUEST_PATH) - 1]


def test_up_installs_git_wrapper_with_mirror_root(tmp_path, fake_msb, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    script = _installed_git_wrapper(fake_msb["calls"])
    assert "AGENT_CIRCUS_GUEST_ROOT-/workspace}" in script
    assert f"AGENT_CIRCUS_MIRROR_ROOT-{tmp_path}}}" in script


def test_up_installs_git_wrapper_without_mirror_root(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text("[git]\nworktree_mirror = false\n")
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    script = _installed_git_wrapper(fake_msb["calls"])
    assert "AGENT_CIRCUS_GUEST_ROOT-/workspace}" in script
    assert "AGENT_CIRCUS_MIRROR_ROOT-''}" in script


def test_format_capacity_gib_and_mib():
    assert format_capacity(5368709120) == "5G"
    assert format_capacity(536870912) == "512M"


def test_up_boots_with_persistent_docker_volume(tmp_path, fake_msb):
    vol = sandbox_name_for_workspace(tmp_path) + "-docker"
    _enable_persistent_docker(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    assert boots[0]["docker_volume"] == vol
    assert boots[0]["docker_disk_mib"] == 10240


def _enable_persistent_docker_with_project_name(workspace: Path) -> None:
    """Write a config with a persistent docker volume and a project name."""
    _enable_persistent_docker(workspace)
    config_file = workspace / ".agent-circus" / "config.toml"
    config_file.write_text(
        '[project]\nname = "my-project"\n' + config_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )


def test_up_names_docker_volume_after_explicit_project_name(tmp_path, fake_msb):
    """``rm --volumes`` looks for this name, so the folder must not matter."""
    _enable_persistent_docker_with_project_name(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert [boot["docker_volume"] for boot in boots] == ["agents-my-project-docker"]


def test_up_accepts_project_name_when_folder_name_is_unusable(tmp_path, fake_msb):
    workspace = tmp_path / "___"
    workspace.mkdir()
    _enable_persistent_docker_with_project_name(workspace)
    result = runner.invoke(app, ["up", "--workspace", str(workspace)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert [boot["docker_volume"] for boot in boots] == ["agents-my-project-docker"]


def test_up_warns_about_docker_volume_named_after_folder(tmp_path, fake_msb):
    old = sandbox_name_for_workspace(tmp_path) + "-docker"
    _enable_persistent_docker_with_project_name(tmp_path)
    fake_msb["volume_list"] = json.dumps(
        [{"name": old, "kind": "disk", "capacity_bytes": 10737418240}]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"agent-circus msb volume rm {old}" in " ".join(result.output.split())
    assert "agents-my-project-docker" in result.output
    assert not [c for c in fake_msb["calls"] if c[:2] == ["volume", "remove"]]


def test_up_does_not_warn_about_old_volume_when_new_one_exists(tmp_path, fake_msb):
    """The warning is for the first boot after the update only."""
    old = sandbox_name_for_workspace(tmp_path) + "-docker"
    _enable_persistent_docker_with_project_name(tmp_path)
    fake_msb["volume_list"] = json.dumps(
        [
            {"name": name, "kind": "disk", "capacity_bytes": 10737418240}
            for name in (old, "agents-my-project-docker")
        ]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert old not in result.output


def test_up_reuses_matching_docker_volume(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    vol = name + "-docker"
    _enable_persistent_docker(tmp_path)
    fake_msb["volume_list"] = json.dumps(
        [{"name": vol, "kind": "disk", "capacity_bytes": 10737418240}]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert len([c for c in fake_msb["calls"] if c[0] == "run"]) == 1


def test_up_fails_on_docker_volume_size_mismatch(tmp_path, fake_msb):
    vol = sandbox_name_for_workspace(tmp_path) + "-docker"
    _enable_persistent_docker(tmp_path)
    fake_msb["volume_list"] = json.dumps(
        [{"name": vol, "kind": "disk", "capacity_bytes": 5368709120}]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert 'docker_disk = "5G"' in result.output
    assert "msb volume rm" in result.output
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_fails_on_docker_volume_kind_mismatch(tmp_path, fake_msb):
    vol = sandbox_name_for_workspace(tmp_path) + "-docker"
    _enable_persistent_docker(tmp_path)
    fake_msb["volume_list"] = json.dumps(
        [{"name": vol, "kind": "dir", "capacity_bytes": None}]
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert not [c for c in fake_msb["calls"] if c[0] == "run"]


def test_up_removes_leftover_sandbox_when_docker_volume_in_use(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    _enable_persistent_docker(tmp_path)
    fake_msb["run_stderr"] = (
        'error: invalid config: volume "x" is already attached with '
        "an incompatible disk mode"
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "in use by another" in result.output
    gateway = fake_msb["gateway"]
    assert gateway.remove_calls == [(name, {"force": True})]
    boots = gateway.boot_calls
    assert boots and boots[0]["docker_volume"] is not None


def test_up_sdk_backend_removes_leftover_sandbox_when_docker_volume_in_use(
    tmp_path, fake_msb, monkeypatch
):
    """The sdk boot cleans up its half-created sandbox like the cli path.

    The SDK error text for an attached volume is only host-verified by
    manual test M12b; the gateway error carries it in its message.
    """
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    name = sandbox_name_for_workspace(tmp_path)
    _enable_persistent_docker(tmp_path)

    async def failing_boot(sandbox_name: str, **kwargs: object) -> None:
        from agent_circus.exceptions import MsbCommandError

        raise MsbCommandError(
            "msb run --detach failed: error: invalid config: volume "
            '"agents-x-docker" is already attached',
            returncode=1,
        )

    monkeypatch.setattr(gateway, "boot", failing_boot)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "in use by another" in result.output
    # The half-created sandbox was removed through the gateway.
    assert gateway.remove_calls == [name]
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "remove")]


def test_up_without_persist_still_uses_mount_owned(tmp_path, fake_msb):
    _enable_docker(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    assert boots[0]["docker_disk_mib"] == 10240
    assert boots[0]["docker_volume"] is None
    assert ["volume", "list", "--format", "json"] not in fake_msb["calls"]


NAMED_DOCKER_MOUNT = {
    "type": "Named",
    "guest": "/var/lib/docker",
    "options": {"readonly": False, "noexec": False},
}


def _inspect_with_named_docker_volume(vol: str, tmp_path: Path | None = None) -> str:
    mounts: list = [{**NAMED_DOCKER_MOUNT, "name": vol}]
    if tmp_path is not None:
        mounts.append({"type": "Bind", "host": str(tmp_path), "guest": "/workspace"})
    return json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": mounts,
                }
            }
        }
    )


def test_up_warns_when_persist_enabled_but_sandbox_has_private_disk(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    _enable_persistent_docker(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = disk_inspect(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" in result.output
    assert "private disk" in result.output


def test_up_warns_when_sandbox_has_volume_but_persist_disabled(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    vol = name + "-docker"
    _enable_docker(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = _inspect_with_named_docker_volume(vol, tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "docker_disk_persist is not set" in result.output


def test_up_does_not_warn_when_docker_volume_matches(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    vol = name + "-docker"
    _enable_persistent_docker(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = _inspect_with_named_docker_volume(vol, tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" not in result.output


def _enable_daemons(tmp_path: Path, extra: str = "") -> None:
    """Write a config with one daemon (port 4096) and a matching port forward.

    :param tmp_path: Workspace directory to place ``.agent-circus`` in.
    :param extra: Extra TOML appended to the generated config.
    """
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_bytes(
        (
            "[[daemons]]\n"
            'name = "web"\n'
            'command = ["python", "-m", "http.server", "4096"]\n'
            "port = 4096\n"
            'env = { A = "1" }\n'
            "[[port_forwards]]\n"
            "container_port = 4096\n"
            "host_port = 14096\n" + extra
        ).encode()
    )


def _install_calls(fake_msb: dict) -> list[list[str]]:
    """Return the daemon-install exec calls recorded by the fake invoker.

    :param fake_msb: Behavior dict of the ``fake_msb`` fixture.
    :returns: Exec argv lists that install the ``web`` daemon.
    """
    return [
        c
        for c in fake_msb["calls"]
        if c[0] == "exec"
        and any("circus-daemon-web" in a for a in c)
        and "s6-svscanctl" in c[-1]
    ]


def test_up_registers_daemons_on_new_sandbox(tmp_path, fake_msb):
    _enable_daemons(tmp_path)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    installs = _install_calls(fake_msb)
    assert len(installs) == 1
    gateway = fake_msb["gateway"]
    # The gateway records the bare command list; strip the argv prefix.
    command = installs[0][installs[0].index("--") + 1 :]
    index = gateway.exec_calls.index(command)
    env = gateway.exec_envs[index] or {}
    assert "CIRCUS_DAEMON_ENV_WEB" in env
    waits = [
        c for c in fake_msb["calls"] if c[0] == "exec" and "TCP:127.0.0.1:4096" in c[-1]
    ]
    assert len(waits) == 1


def test_up_without_daemons_does_not_touch_s6_services(tmp_path, fake_msb):
    """Without daemons only the router service (always installed) is touched."""
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [
        c for c in fake_msb["calls"] if c[0] == "exec" and "CIRCUS_DAEMON_ENV_" in c[-1]
    ]


def test_up_registers_daemons_in_already_running_sandbox(tmp_path, fake_msb):
    _enable_daemons(tmp_path)
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert not [c for c in fake_msb["calls"] if c[0] in ("run", "start")]
    assert len(_install_calls(fake_msb)) == 1


def test_exec_does_not_register_daemons(tmp_path, fake_msb):
    _enable_daemons(tmp_path)
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    assert not _install_calls(fake_msb)


def test_stop_stops_daemons_before_init_shutdown(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    _enable_daemons(tmp_path)
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    calls = fake_msb["calls"]
    stop_all = [
        i
        for i, c in enumerate(calls)
        if c[0] == "exec" and "s6-svc -wD" in c[-1] and "kill -TERM 1" not in c[-1]
    ]
    kill = [i for i, c in enumerate(calls) if c[-3:] == ["sh", "-c", "kill -TERM 1"]]
    assert stop_all and kill
    assert stop_all[0] < kill[0]


def test_stop_runs_stop_script_for_harness_only_daemon(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path, status="Running")
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[daemons]]\nname = "hweb"\ncommand = ["sleep", "1"]\n',
    )
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    calls = fake_msb["calls"]
    stop_all = [
        c
        for c in calls
        if c[0] == "exec" and "s6-svc -wD" in c[-1] and "kill -TERM 1" not in c[-1]
    ]
    assert stop_all


def test_stop_runs_stop_script_when_harness_definition_is_broken(tmp_path, fake_msb):
    name = existing_workspace_project(fake_msb, tmp_path, status="Running")
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_definition(config_dir / "harnesses", "sample", "name = ")
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]
    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    calls = fake_msb["calls"]
    stop_all = [
        c
        for c in calls
        if c[0] == "exec" and "s6-svc -wD" in c[-1] and "kill -TERM 1" not in c[-1]
    ]
    assert stop_all


def test_stop_syncs_the_guest_before_the_init_shutdown(tmp_path, fake_msb):
    """Files written just before the stop must survive: sync, then shutdown.

    M10 showed files written seconds before agent-circus stop coming
    back with 0 bytes after start: ext4 kept the inode, the data was
    never flushed. The shared stop flow runs a best-effort sync before
    it asks the init to shut the sandbox down.
    """
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]

    result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    sync = [i for i, c in enumerate(calls) if c[0] == "exec" and c[-1:] == ["sync"]]
    kill = [i for i, c in enumerate(calls) if c[-3:] == ["sh", "-c", "kill -TERM 1"]]
    assert sync and kill
    assert sync[0] < kill[0]


def test_stop_sync_failure_does_not_block_the_stop(tmp_path, fake_msb):
    """A failed or hanging sync is logged, and the shutdown still runs."""
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["pid1"] = "s6-svscan\n"
    fake_msb["list_outputs"] = [
        json.dumps([{"name": name, "status": "Running"}]),
        json.dumps([{"name": name, "status": "Stopped"}]),
    ]
    gateway = fake_msb["gateway"]
    seen_timeouts: list[float | None] = []
    real_exec = gateway.exec

    async def exec_with_failing_sync(sandbox_name, command, **kwargs):
        if command == ["sync"]:
            seen_timeouts.append(kwargs.get("timeout"))
            raise MsbCommandError("exec timed out", returncode=-1)
        return await real_exec(sandbox_name, command, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(gateway, "exec", exec_with_failing_sync)
    try:
        result = runner.invoke(app, ["stop", "--workspace", str(tmp_path)])
    finally:
        monkeypatch.undo()

    assert result.exit_code == 0
    # The sync's bound rides the exec call, so the work really stops.
    assert seen_timeouts == [cli_module.STOP_SYNC_TIMEOUT_S]
    calls = fake_msb["calls"]
    kill = [i for i, c in enumerate(calls) if c[-3:] == ["sh", "-c", "kill -TERM 1"]]
    assert kill


def test_daemon_url_maps_wildcard_host_to_loopback():
    config = parse_config(
        {"port_forwards": [{"guest_port": 4096, "host_port": 14096, "host": "0.0.0.0"}]}
    )
    assert cli_module._daemon_url(config, 4096) == "http://127.0.0.1:14096"


def test_daemon_url_wraps_ipv6_host_in_brackets():
    config = parse_config(
        {"port_forwards": [{"guest_port": 4096, "host_port": 14096, "host": "::1"}]}
    )
    assert cli_module._daemon_url(config, 4096) == "http://[::1]:14096"


def test_daemon_url_returns_none_without_matching_forward():
    config = parse_config({})
    assert cli_module._daemon_url(config, 4096) is None


def test_daemon_url_returns_none_for_udp_forward():
    config = parse_config(
        {"port_forwards": [{"guest_port": 4096, "host_port": 14096, "protocol": "udp"}]}
    )
    assert cli_module._daemon_url(config, 4096) is None


def test_daemon_envs_defaults_home_to_guest_root():
    config = parse_config({"daemons": [{"name": "web", "command": ["x"]}]})
    envs = cli_module._daemon_envs(config)
    assert envs["web"][0]["HOME"] == GUEST_HOME
    # The default is literal; it must not expand as a guest shell word.
    assert "HOME" not in envs["web"][1]


def test_daemon_envs_explicit_home_wins_over_default():
    config = parse_config(
        {"daemons": [{"name": "web", "command": ["x"], "env": {"HOME": "/data"}}]}
    )
    envs = cli_module._daemon_envs(config)
    assert envs["web"][0]["HOME"] == "/data"


def test_daemon_envs_daemon_env_overrides_passthrough(monkeypatch):
    monkeypatch.setenv("CIRCUS_TEST_VAR", "from-host")
    config = parse_config(
        {
            "env_passthrough": ["CIRCUS_TEST_VAR"],
            "daemons": [
                {
                    "name": "web",
                    "command": ["x"],
                    "env_passthrough": ["CIRCUS_TEST_VAR"],
                    "env": {"CIRCUS_TEST_VAR": "from-daemon"},
                }
            ],
        }
    )
    envs = cli_module._daemon_envs(config)
    assert envs["web"][0]["CIRCUS_TEST_VAR"] == "from-daemon"
    # The daemon's own env entry wins, but has no $ -> literal.
    assert envs["web"][1] == set()


def test_up_boot_adds_router_port_forward(tmp_path, fake_msb, monkeypatch):
    """The boot adds one extra forward to the guest router port."""
    monkeypatch.setattr(cli_module, "pick_free_port", lambda: 51234)
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    assert ("127.0.0.1", 51234, ROUTER_GUEST_PORT, "tcp") in boots[0]["ports"]


def test_up_boot_without_init_has_no_router_forward(tmp_path, fake_msb):
    """Without s6 the router cannot run, so no forward is published."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[msb.sandbox]\ninit = "none"\n')
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert not [p for p in boots[0]["ports"] if p[2] == ROUTER_GUEST_PORT]


def test_port_drift_ignores_router_forward(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Running")
    name = sandbox_name_for_workspace(tmp_path)
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b"[[port_forwards]]\ncontainer_port = 8000\n"
    )
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = project_inspect(
        tmp_path,
        network={
            "ports": [
                {
                    "guest_port": 8000,
                    "host_bind": "127.0.0.1",
                    "host_port": 8000,
                    "protocol": "tcp",
                },
                {
                    "guest_port": 7780,
                    "host_bind": "127.0.0.1",
                    "host_port": 51234,
                    "protocol": "tcp",
                },
            ]
        },
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "differ" not in result.output


def test_start_warns_when_router_port_is_taken(tmp_path, fake_msb):
    existing_workspace_project(fake_msb, tmp_path, status="Stopped")
    # The ownership list sees the sandbox; the running-only probe (the
    # fake replays a queued empty list) sees none, so the start path
    # treats it as stopped and checks the router port.
    fake_msb["list_outputs"] = [
        json.dumps(
            [{"name": sandbox_name_for_workspace(tmp_path), "status": "Stopped"}]
        ),
        json.dumps([]),
        json.dumps([]),
    ]
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    try:
        host_port = blocker.getsockname()[1]
        fake_msb["inspect_json"] = project_inspect(
            tmp_path,
            network={
                "ports": [
                    {
                        "guest_port": 7780,
                        "host_bind": "127.0.0.1",
                        "host_port": host_port,
                        "protocol": "tcp",
                    }
                ]
            },
        )
        result = runner.invoke(app, ["start", "--workspace", str(tmp_path)])
        assert result.exit_code == 0
        assert "Router port" in result.output
        assert "re-created" in result.output
    finally:
        blocker.close()


def test_up_installs_router_before_daemons(tmp_path, fake_msb):
    """The router install exec runs before the daemon install exec."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 4096\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    execs = [c for c in fake_msb["calls"] if c[0] == "exec" and len(c) >= 4]
    router_indexes = [i for i, c in enumerate(execs) if "circus-router" in c[-1]]
    daemon_indexes = [i for i, c in enumerate(execs) if "CIRCUS_DAEMON_ENV_" in c[-1]]
    assert router_indexes and daemon_indexes
    assert router_indexes[0] < daemon_indexes[0]


def test_router_install_failure_does_not_abort_up(tmp_path, fake_msb):
    """A failed router install only warns; up still registers daemons."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 4096\n'
    )
    real_run = FakeInvoker.run

    def run_with_router_failure(self, args, **kwargs):
        if args[0] == "exec" and "circus-router" in args[-1]:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return real_run(self, args, **kwargs)

    FakeInvoker.run = run_with_router_failure
    try:
        result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    finally:
        FakeInvoker.run = real_run
    assert result.exit_code == 0
    assert "Router" in result.output or "router" in result.output
    assert [
        c for c in fake_msb["calls"] if c[0] == "exec" and "CIRCUS_DAEMON_ENV_" in c[-1]
    ]


def test_up_rejects_noncanonical_workspace_mount_before_any_side_effect(
    tmp_path, fake_msb
):
    """`"." = "/project"` fails at config load, before any VM operation."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[msb.mounts]\n"." = "/project"\n')
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "[msb.mounts]" in result.output
    assert "/project" in result.output
    assert "/workspace" in result.output
    # No sandbox creation, state change, guest command, or file copy ran.
    assert not [
        c
        for c in fake_msb.get("calls", [])
        if c[0] in ("run", "start", "exec", "copy", "remove")
    ]


def test_up_accepts_extra_mounts_next_to_workspace_mount(tmp_path, fake_msb):
    """An extra mount alongside the canonical workspace mount boots."""
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[msb.mounts]\n"." = "/workspace"\n"/data" = "/data:ro"\n'
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    boots = fake_msb["gateway"].boot_calls
    assert len(boots) == 1
    mounts = boots[0]["mounts"]
    assert (str(tmp_path), "/workspace", False) in mounts
    assert ("/data", "/data", True) in mounts


def test_up_reuse_verifies_masks_against_sandbox_not_prospective_mounts(
    tmp_path, fake_msb, monkeypatch, tmp_path_factory
):
    """An existing sandbox is judged by its own mounts, not a new boot's.

    The harness config mount (~/.codex) contains XDG_STATE_HOME, so a
    fresh sandbox would be rejected: the mask source would sit inside a
    share. The running sandbox's saved masks match its actual mounts, so
    reuse must pass instead of failing on the prospective list.
    """
    from agent_circus.config import shadow_source_file

    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text(
        'shadow = [".env"]\n[git]\nworktree_mirror = false\n'
    )
    # HOME stays outside the workspace share: the source must only be
    # inside the harness mount for this test, not inside the workspace.
    home = tmp_path_factory.mktemp("reuse-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".codex" / "state"))
    # The collector reads the real resolver in config.py, so the harness
    # directory must actually exist for the mount to be proposed.
    (home / ".codex").mkdir()
    name = sandbox_name_for_workspace(tmp_path)
    workspace_mount = {"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}
    mask = {
        "type": "Bind",
        "host": str(shadow_source_file()),
        "guest": "/workspace/.env",
        "options": {"readonly": True},
    }
    fake_msb["list_output"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_json"] = json.dumps(
        {
            "config": {"spec": {"mounts": [workspace_mount]}},
            "active_config": {"spec": {"mounts": [workspace_mount, mask]}},
        }
    )
    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert not [c for c in fake_msb["calls"] if c and c[0] == "run"]
