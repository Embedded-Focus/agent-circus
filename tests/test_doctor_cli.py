"""CLI tests for ``agent-circus doctor``: wiring, formats, exit codes."""

import json
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition
from typer.testing import CliRunner

import agent_circus.doctor as doctor_module
from agent_circus.cli import app
from agent_circus.exceptions import AgentCircusError
from agent_circus.hostports import pick_free_port
from agent_circus.msb import MsbBinary, MsbCommandError

runner = CliRunner()


class FakeInvoker:
    """Scripted fake invoker for the doctor CLI tests.

    Behavior comes from the class-level ``behavior`` mapping:
    ``list_output`` (JSON string) for ``msb list``, ``fail_list`` to
    raise instead, and ``inspect_json`` for ``msb inspect``.
    """

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("invocations", []).append(args)
        if args[0] == "list":
            if self.behavior.get("fail_list"):
                raise AgentCircusError(
                    "msb list failed with exit code 1: "
                    "'/msb' is not owned by this account"
                )
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": self.behavior.get("list_output", "[]"),
                    "stderr": "",
                },
            )()
        if args[0] == "inspect":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": self.behavior.get("inspect_json", "{}"),
                    "stderr": "",
                },
            )()
        text = " ".join(args)
        for marker, (rc, out) in self.behavior.get("exec_handlers", {}).items():
            if marker in text:
                return type("R", (), {"returncode": rc, "stdout": out, "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()


class FakeGateway:
    """Async gateway for the doctor CLI tests, driven by ``behavior``.

    Serves the sandbox list and saved-config reads from the same
    ``behavior`` mapping the fake invoker uses, so the doctor command
    never touches the real SDK.
    """

    behavior: ClassVar[dict] = {}

    async def list_sandboxes(self, *, running_only: bool = False):
        from agent_circus.sandbox import parse_sandbox_list_output

        self.behavior.setdefault("invocations", []).append(["list"])
        if self.behavior.get("fail_list"):
            raise AgentCircusError(
                "msb list failed with exit code 1: '/msb' is not owned by this account"
            )
        return parse_sandbox_list_output(self.behavior.get("list_output", "[]"))

    async def saved_config(self, name: str) -> str:
        return self.behavior.get("inspect_json", "{}")

    async def exec(self, name, command, *, check=True, timeout=None, **kwargs):
        from agent_circus.msb_sdk import ExecOutcome

        text = " ".join(command)
        for marker, (rc, out) in self.behavior.get("exec_handlers", {}).items():
            if marker in text:
                return ExecOutcome(exit_code=rc, stdout=out, stderr="")
        return ExecOutcome(exit_code=0, stdout="", stderr="")

    async def image_exists(self, reference: str) -> bool:
        return self.behavior.get("image_present", True)


@pytest.fixture
def doctor_env(tmp_path, monkeypatch):
    """Isolate config and fake the msb binary for doctor runs."""
    FakeInvoker.behavior = {}
    FakeGateway.behavior = FakeInvoker.behavior
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    fake_binary = tmp_path / "bin" / "msb"
    fake_binary.parent.mkdir()
    fake_binary.write_text("#!/bin/sh\necho 'msb 0.7.12'\n")
    fake_binary.chmod(0o755)
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: MsbBinary(fake_binary, "[msb] binary"),
    )
    monkeypatch.setattr(doctor_module, "expected_msb_version", lambda: "0.7.12")
    monkeypatch.setattr(doctor_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(doctor_module, "MsbSdkGateway", lambda _b: FakeGateway())
    return tmp_path


def test_doctor_text_report_and_exit_zero(doctor_env):
    result = runner.invoke(app, ["doctor", "--workspace", str(doctor_env)])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Agent Circus Doctor")
    assert "PASS" in result.output
    assert "msb can read its sandbox storage" in result.output
    assert "FAIL" not in result.output
    last_line = result.output.splitlines()[-1]
    assert "failed" not in last_line


def test_doctor_exit_one_on_failed_check(doctor_env):
    FakeInvoker.behavior["fail_list"] = True
    result = runner.invoke(app, ["doctor", "--workspace", str(doctor_env)])
    assert result.exit_code == 1
    assert "FAIL" in result.output
    assert "Remedy:" in result.output


def test_doctor_json_is_a_single_valid_document(doctor_env):
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert result.exit_code == 0
    document = json.loads(result.output)
    assert document["schema_version"] == 1
    assert document["ok"] is True
    assert document["summary"]["fail"] == 0
    assert next(r["id"] for r in document["results"]) == "host.platform"
    assert set(document["results"][0]) == {
        "id",
        "status",
        "summary",
        "detail",
        "remedy",
    }


def test_doctor_json_exit_one_and_ok_false(doctor_env):
    FakeInvoker.behavior["fail_list"] = True
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert result.exit_code == 1
    document = json.loads(result.output)
    assert document["ok"] is False
    # The failing list is reported twice: the runtime probe and the
    # storage check both read it through the gateway.
    assert document["summary"]["fail"] == 2


def test_doctor_json_verbose_stays_valid_json(doctor_env):
    result = runner.invoke(
        app,
        ["doctor", "--workspace", str(doctor_env), "--format", "json", "--verbose"],
    )
    assert result.exit_code == 0
    document = json.loads(result.output)
    assert document["schema_version"] == 1
    binary_results = [r for r in document["results"] if r["id"] == "msb.binary"]
    assert binary_results[0]["detail"].startswith("Resolved msb binary: ")


def test_doctor_text_verbose_shows_resolved_path(doctor_env):
    result = runner.invoke(app, ["doctor", "--workspace", str(doctor_env), "--verbose"])
    assert result.exit_code == 0
    assert "Resolved msb binary:" in result.output


def test_doctor_rejects_unknown_format(doctor_env):
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "yaml"]
    )
    assert result.exit_code != 0
    assert "text or json" in result.output


def test_doctor_json_does_not_leak_env_values(doctor_env, tmp_path):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[env]\nSECRET_TOKEN = "hunter2-secret"\n'
    )
    result = runner.invoke(
        app, ["doctor", "--workspace", str(tmp_path), "--format", "json", "--verbose"]
    )
    assert result.exit_code == 0
    assert "hunter2-secret" not in result.output


def test_doctor_reports_invalid_config_as_fail(doctor_env, tmp_path):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"not [ valid toml")
    result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "FAIL" in result.output
    assert "config.parse" in result.output


def test_doctor_uses_workspace_sandbox_from_single_list(doctor_env):
    FakeInvoker.behavior["list_output"] = json.dumps(
        [
            {
                "name": "agents-demo",
                "status": "Running",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            }
        ]
    )
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert result.exit_code == 0
    list_calls = [
        args for args in FakeGateway.behavior["invocations"] if args == ["list"]
    ]
    assert len(list_calls) == 1


def test_doctor_json_reports_workspace_and_port_checks(doctor_env):
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert result.exit_code == 0
    document = json.loads(result.output)
    ids = [r["id"] for r in document["results"]]
    assert ids.index("config.paths") < ids.index("workspace.worktree")
    assert ids.index("workspace.worktrees") < ids.index("msb.binary")
    assert ids.index("ports.forwarded") < ids.index("ports.proxy")
    assert "ports.forwarded" in ids and "ports.proxy" in ids


def test_doctor_json_warns_on_occupied_configured_port(doctor_env):
    import socket

    host_port = pick_free_port()
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", host_port))
    blocker.listen(1)
    try:
        config_dir = doctor_env / ".agent-circus"
        config_dir.mkdir()
        (config_dir / "config.toml").write_bytes(
            f"[[port_forwards]]\nguest_port = 8000\nhost_port = {host_port}\n".encode()
        )
        result = runner.invoke(
            app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
        )
        assert result.exit_code == 0
        document = json.loads(result.output)
        forwarded = next(r for r in document["results"] if r["id"] == "ports.forwarded")
        assert forwarded["status"] == "warn"
        assert str(host_port) in (forwarded["detail"] or "")
    finally:
        blocker.close()


def test_doctor_harness_settings_never_shows_values(doctor_env, monkeypatch):
    config_dir = doctor_env / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text(
        '[harnesses]\nenabled = ["sample"]\n'
        '[harnesses.sample.settings]\nmodel = "configured-model-secret"\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """[settings.model]
description = "Model name"
required = true

[settings.token]
description = "Secret token"
host_env = "SAMPLE_TOKEN"
required = true
""",
    )
    monkeypatch.setenv("SAMPLE_TOKEN", "host-token-secret")

    text_result = runner.invoke(app, ["doctor", "--workspace", str(doctor_env)])
    assert text_result.exit_code == 0, text_result.output
    assert "configured-model-secret" not in text_result.output
    assert "host-token-secret" not in text_result.output
    assert "sample.model: set" in text_result.output
    assert "sample.token: set" in text_result.output

    json_result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert json_result.exit_code == 0, json_result.output
    assert "configured-model-secret" not in json_result.output
    assert "host-token-secret" not in json_result.output
    document = json.loads(json_result.output)
    by_id = {r["id"]: r for r in document["results"]}
    settings = by_id["harness.settings"]
    assert settings["status"] == "pass"
    assert settings["summary"] == "All required harness settings have a value."
    assert "sample.model: set" in settings["detail"]
    assert "sample.token: set" in settings["detail"]


def test_doctor_unknown_setting_fails_harness_definitions(doctor_env):
    config_dir = doctor_env / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text(
        '[harnesses]\nenabled = ["sample"]\n[harnesses.sample.settings]\nnope = "x"\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[settings.model]\ndescription = "Model name"\n',
    )

    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )

    assert result.exit_code == 1
    document = json.loads(result.output)
    by_id = {r["id"]: r for r in document["results"]}
    assert by_id["harness.definitions"]["status"] == "fail"
    assert by_id["harness.settings"]["status"] == "skip"
    assert (
        by_id["harness.settings"]["summary"]
        == "Skipped: the harness selection is invalid."
    )


def test_doctor_json_with_running_sandbox(doctor_env):
    from agent_circus.config import sandbox_name_for_workspace

    name = sandbox_name_for_workspace(doctor_env)
    FakeInvoker.behavior["list_output"] = json.dumps(
        [{"name": name, "status": "Running"}]
    )
    FakeInvoker.behavior["inspect_json"] = json.dumps(
        {
            "config": {
                "spec": {
                    "root_disk": {"kind": "managed", "size_mib": 4096},
                    "mounts": [
                        {
                            "type": "Bind",
                            "host": str(doctor_env),
                            "guest": "/workspace",
                        }
                    ],
                },
                "network": {"ports": []},
            },
            "active_config": {
                "spec": {
                    "root_disk": {"kind": "managed", "size_mib": 4096},
                    "mounts": [
                        {
                            "type": "Bind",
                            "host": str(doctor_env),
                            "guest": "/workspace",
                        }
                    ],
                },
                "network": {"ports": []},
            },
        }
    )
    FakeInvoker.behavior["exec_handlers"] = {"/proc/1/comm": (0, "s6-svscan\n")}
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert result.exit_code == 0
    document = json.loads(result.output)
    by_id = {r["id"]: r for r in document["results"]}
    assert by_id["sandbox.exists"]["status"] == "pass"
    assert by_id["sandbox.state"]["status"] == "pass"
    assert by_id["sandbox.exec"]["status"] == "pass"
    assert by_id["sandbox.exists"]["remedy"] is None


def test_doctor_json_warns_when_sandbox_missing(doctor_env):
    result = runner.invoke(
        app, ["doctor", "--workspace", str(doctor_env), "--format", "json"]
    )
    assert result.exit_code == 0
    document = json.loads(result.output)
    by_id = {r["id"]: r for r in document["results"]}
    assert by_id["sandbox.exists"]["status"] == "warn"
    assert by_id["sandbox.exists"]["remedy"] == "Run: agent-circus up"
    assert by_id["sandbox.exec"]["status"] == "skip"
    assert by_id["sandbox.router"]["status"] == "skip"


def test_doctor_text_counts_sandbox_skips(doctor_env):
    result = runner.invoke(app, ["doctor", "--workspace", str(doctor_env)])
    assert result.exit_code == 0
    assert "skipped" in result.output.splitlines()[-1]
    assert "WARN" in result.output


def test_doctor_json_verbose_never_leaks_command_error_secrets(doctor_env):
    """Command error message and stderr must not reach the JSON report."""
    secret_message = "msb list failed with exit code 1: token MSG-SECRET-1"
    secret_stderr = "substitution trace STDERR-SECRET-2"

    class CommandErrorGateway(FakeGateway):
        async def list_sandboxes(self, *, running_only: bool = False):
            raise MsbCommandError(secret_message, returncode=1, stderr=secret_stderr)

    doctor_module.MsbSdkGateway = cast("Any", lambda _b: CommandErrorGateway())
    result = runner.invoke(
        app,
        ["doctor", "--workspace", str(doctor_env), "--format", "json", "--verbose"],
    )
    assert result.exit_code == 1
    for marker in (secret_message, secret_stderr):
        assert marker not in result.output


def test_doctor_json_never_leaks_configuration_secrets(doctor_env):
    """A configuration value echoed in a parse error must not leak."""
    secret = "CFG-STORE-SECRET"
    user_config = doctor_env / "xdg-config" / "agent-circus"
    user_config.mkdir(parents=True)
    (user_config / "config.toml").write_text(f'[skills]\nstore = "{secret}"\n')
    result = runner.invoke(
        app,
        ["doctor", "--workspace", str(doctor_env), "--format", "json", "--verbose"],
    )
    assert result.exit_code == 1
    assert secret not in result.output
    assert "config.parse" in result.output


def test_doctor_text_keeps_safe_permission_remedy(doctor_env):
    """A known storage permission failure keeps the static remedy text."""
    import agent_circus.doctor as dm
    from agent_circus.msb import MsbCommandError

    class PermissionGateway(FakeGateway):
        async def list_sandboxes(self, *, running_only: bool = False):
            raise MsbCommandError(
                "msb list failed with exit code 1",
                returncode=1,
                stderr="'/msb' is not owned by this account",
            )

    dm.MsbSdkGateway = cast("Any", lambda _b: PermissionGateway())
    result = runner.invoke(app, ["doctor", "--workspace", str(doctor_env)])
    assert result.exit_code == 1
    assert "owned by another account" in result.output
