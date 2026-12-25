"""CLI tests for the composite image in the lifecycle commands.

The tests patch ``agent_circus.cli.prepare_composite_image`` and fake the
``msb`` binary, so they run without the network and without msb.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import CallsGateway
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.base_image import PullPolicy
from agent_circus.cli import app
from agent_circus.composite import PreparedImage
from agent_circus.config import sandbox_name_for_workspace
from agent_circus.exceptions import BaseChangeDeclined, HarnessInstallError

runner = CliRunner()

TAG = "localhost/agent-circus:cccccccccccc"
BASE_TAG = "localhost/agent-circus-base:bbbbbbbbbbbb"


class FakeInvoker:
    """Records invocations; scripted per-subcommand behavior."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[:2] == ["volume", "list"]:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if args[:2] == ["image", "list"]:
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("image_list", "[]"),
                stderr="",
            )
        if args[:2] == ["image", "remove"]:
            return SimpleNamespace(
                returncode=self.behavior.get("remove_rc", 0),
                stdout="",
                stderr=self.behavior.get("remove_stderr", ""),
            )
        if args[0] == "list":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("list_output", json.dumps([])),
                stderr="",
            )
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("inspect_json", "{}"),
                stderr="",
            )
        if args[0] == "exec" and args[-2:] == ["cat", "/proc/1/comm"]:
            return SimpleNamespace(returncode=0, stdout="init.krun\n", stderr="")
        if args[0] == "exec" and args[-2:] == ["docker", "info"]:
            if not self.behavior.get("dockerd_ready", True):
                return SimpleNamespace(returncode=1, stdout="", stderr="denied")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def fake_msb(monkeypatch, tmp_path):
    """Patch the CLI invoker and give a workspace-owned inspect answer."""
    FakeInvoker.behavior = {}
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    monkeypatch.setattr(cli_module, "SSH_AGENT_PROBE_DELAY", 0)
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
    fake_gateway = CallsGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: fake_gateway)
    FakeInvoker.behavior["gateway"] = fake_gateway
    return FakeInvoker.behavior


@pytest.fixture
def preparations(monkeypatch):
    """Patch the image preparation and record every call.

    The fake returns :data:`TAG` without a load. Tests re-patch
    ``cli_module.prepare_composite_image`` with ``monkeypatch`` when they
    need another result.

    :param monkeypatch: Pytest environment patch helper.
    :returns: Dict with the calls (args, kwargs) under ``"calls"``.
    """
    recorded: dict = {"calls": []}

    def fake_prepare(invoker, config, harnesses, policy, **kwargs):
        recorded["calls"].append({"policy": policy, "kwargs": kwargs})
        return PreparedImage(tag=TAG, base_tag=None, loaded=False, installed=())

    monkeypatch.setattr(cli_module, "prepare_composite_image", fake_prepare)
    return recorded


@pytest.fixture
def capture_records():
    """Capture the ``agent_circus.cli`` log records at DEBUG level.

    :returns: Function that runs ``runner.invoke`` and returns
        ``(result, records)``.
    """

    def run(*args, **kwargs):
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
            result = runner.invoke(app, *args, **kwargs)
        finally:
            cli_logger.removeHandler(handler)
            cli_logger.setLevel(old_level)
        return result, records

    return run


def messages(records: list[logging.LogRecord], level: int) -> list[str]:
    """Return the message texts of the records at *level* or above."""
    return [r.getMessage() for r in records if r.levelno >= level]


def boot_calls(behavior: dict) -> list[dict]:
    """Return the recorded gateway boot calls (the sandbox boots)."""
    gateway = behavior.get("gateway")
    return gateway.boot_calls if gateway is not None else []


def running_sandbox_entry(tmp_path: Path, image: str) -> str:
    """Return a ``msb list`` JSON with one running workspace sandbox."""
    return json.dumps(
        [
            {
                "name": sandbox_name_for_workspace(tmp_path),
                "status": "Running",
                "image": image,
            }
        ]
    )


def test_up_prepares_image_for_new_sandbox_and_boots_with_its_tag(
    tmp_path, fake_msb, preparations, capture_records
):
    result, _ = capture_records(["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert len(preparations["calls"]) == 1
    boots = boot_calls(fake_msb)
    assert len(boots) == 1
    assert boots[0]["image"] == TAG


def test_up_does_not_prepare_image_for_existing_sandbox(
    tmp_path, fake_msb, preparations, capture_records
):
    fake_msb["list_output"] = running_sandbox_entry(tmp_path, TAG)
    result, _ = capture_records(["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert preparations["calls"] == []
    assert boot_calls(fake_msb) == []


def test_up_passes_pull_option_and_yes(
    tmp_path, fake_msb, preparations, capture_records
):
    result, _ = capture_records(
        ["up", "--workspace", str(tmp_path), "--pull", "always", "--yes"]
    )
    assert result.exit_code == 0
    call = preparations["calls"][0]
    assert call["policy"] is PullPolicy.ALWAYS
    confirm = call["kwargs"]["confirm_major_change"]
    assert confirm is not None
    assert confirm("1.0.0", "2.0.0") is True


def test_up_rejects_invalid_pull_value(tmp_path, fake_msb, preparations):
    result = runner.invoke(
        app, ["up", "--workspace", str(tmp_path), "--pull", "sometimes"]
    )
    assert result.exit_code == 2
    assert "missing, always, never" in result.output
    assert preparations["calls"] == []


def test_up_build_option_is_gone(tmp_path):
    result = runner.invoke(app, ["up", "--build", "--workspace", str(tmp_path)])
    assert result.exit_code == 2
    assert "No such option" in result.output


def test_import_command_is_gone(tmp_path):
    result = runner.invoke(app, ["import", "x.tar", "--workspace", str(tmp_path)])
    assert result.exit_code == 2
    assert "No such command" in result.output


def test_exec_prepares_image_with_config_pull_policy(
    tmp_path, fake_msb, preparations, capture_records, monkeypatch
):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text('[image]\npull = "always"\n')
    # exec runs the msb binary directly; /bin/true answers every call.
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/bin/true"))
    result, _ = capture_records(["exec", "--workspace", str(tmp_path), "--", "true"])
    assert result.exit_code == 0
    assert preparations["calls"][0]["policy"] is PullPolicy.ALWAYS


def test_major_change_without_terminal_stops_with_hint(
    tmp_path, fake_msb, capture_records, monkeypatch
):
    def declining_prepare(invoker, config, harnesses, policy, **kwargs):
        confirm = kwargs["confirm_major_change"]
        if confirm is None or not confirm("1.0.0", "2.0.0"):
            raise BaseChangeDeclined("The base image change was not accepted.")
        return PreparedImage(tag=TAG, base_tag=None, loaded=False, installed=())

    monkeypatch.setattr(cli_module, "prepare_composite_image", declining_prepare)
    result, _ = capture_records(["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Run 'agent-circus up --yes' to accept it." in result.output
    assert boot_calls(fake_msb) == []


def test_major_change_with_yes_continues(
    tmp_path, fake_msb, capture_records, monkeypatch
):
    def declining_prepare(invoker, config, harnesses, policy, **kwargs):
        confirm = kwargs["confirm_major_change"]
        if confirm is None or not confirm("1.0.0", "2.0.0"):
            raise BaseChangeDeclined("The base image change was not accepted.")
        return PreparedImage(tag=TAG, base_tag=None, loaded=False, installed=())

    monkeypatch.setattr(cli_module, "prepare_composite_image", declining_prepare)
    result, _ = capture_records(["up", "--yes", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert len(boot_calls(fake_msb)) == 1


def test_prepare_failure_prints_install_log_tail(
    tmp_path, fake_msb, capture_records, monkeypatch
):
    log_path = tmp_path / "install.log"
    log_path.write_text("line one\nlayer install failed: exit 1\n")

    def failing_prepare(invoker, config, harnesses, policy, **kwargs):
        raise HarnessInstallError("Installing the harness layers failed.", log_path)

    monkeypatch.setattr(cli_module, "prepare_composite_image", failing_prepare)
    result, _ = capture_records(["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Error: Installing the harness layers failed." in result.output
    assert f"Log: {log_path}" in result.output
    assert "layer install failed: exit 1" in result.output
    assert boot_calls(fake_msb) == []


def test_cleanup_removes_only_unused_agent_circus_tags(
    tmp_path, fake_msb, capture_records, monkeypatch
):
    monkeypatch.setattr(
        cli_module,
        "prepare_composite_image",
        lambda *a, **k: PreparedImage(
            tag=TAG, base_tag=BASE_TAG, loaded=True, installed=()
        ),
    )
    fake_msb["image_list"] = json.dumps(
        [
            {"reference": "localhost/agent-circus:111111111111"},
            {"reference": "localhost/agent-circus-base:aaaaaaaaaaaa"},
            {"reference": TAG},
            {"reference": BASE_TAG},
            {"reference": "docker.io/library/msb-agents:26"},
            {"reference": "localhost/agent-circus:notahash12!"},
        ]
    )
    result, records = capture_records(["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    removes = [c for c in fake_msb["calls"] if c[:2] == ["image", "remove"]]
    assert removes == [
        ["image", "remove", "localhost/agent-circus:111111111111"],
        ["image", "remove", "localhost/agent-circus-base:aaaaaaaaaaaa"],
    ]
    infos = "\n".join(messages(records, logging.INFO))
    assert "Removed old image localhost/agent-circus:111111111111." in infos
    assert "Removed old image localhost/agent-circus-base:aaaaaaaaaaaa." in infos


def test_build_prints_ready_tag(tmp_path, fake_msb, preparations):
    result = runner.invoke(app, ["build", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"Image {TAG} is ready." in result.output


def test_build_print_tag_without_prepared_image_fails(tmp_path):
    result = runner.invoke(app, ["build", "--print-tag", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "the image is not prepared yet" in result.output
    assert "Run agent-circus build first." in result.output


def test_start_skips_drift_check_when_current_tag_unknown(
    tmp_path, fake_msb, preparations, capture_records, monkeypatch
):
    monkeypatch.setattr(cli_module, "current_composite_tag", lambda *a, **k: None)
    fake_msb["list_output"] = json.dumps(
        [
            {
                "name": sandbox_name_for_workspace(tmp_path),
                "status": "Stopped",
                "image": "localhost/agent-circus:111111111111",
            }
        ]
    )
    result, records = capture_records(["start", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    debugs = "\n".join(m for m in messages(records, logging.DEBUG))
    assert "skipping the image drift check" in debugs
    assert not any("uses image" in m for m in messages(records, logging.WARNING))


def test_drift_warning_names_up_without_build(
    tmp_path, fake_msb, preparations, capture_records, monkeypatch
):
    monkeypatch.setattr(
        cli_module,
        "current_composite_tag",
        lambda *a, **k: "localhost/agent-circus:222222222222",
    )
    fake_msb["list_output"] = running_sandbox_entry(
        tmp_path, "localhost/agent-circus:111111111111"
    )
    result, records = capture_records(["up", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    warnings = "\n".join(messages(records, logging.WARNING))
    assert "uses image localhost/agent-circus:111111111111" in warnings
    assert "the current image is localhost/agent-circus:222222222222" in warnings
    assert "agent-circus rm -f && agent-circus up." in warnings
