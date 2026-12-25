"""Tests for the harness startup hooks (hook names, runner, lifecycle)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast

import pytest
from conftest import CallsGateway
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.config import (
    CONFIG_DIR_NAME,
    parse_config,
    resolve_proxy_port,
    sandbox_name_for_workspace,
)
from agent_circus.harness import (
    resolve_harness_settings,
    select_harnesses,
    with_harnesses,
)
from agent_circus.hooks import HARNESS_HOOK_PREFIX, build_run_script, is_hook_name
from agent_circus.msb import MsbInvoker

runner = CliRunner()

STARTUP_TOML = """\
name = "{name}"
description = "Harness with a startup hook"
image_api = "1"

[install]
file = "install.sh"

[hooks.startup]
file = "startup.sh"
required = {required}
"""

#: Guest log path of a harness hook, as named in the failure hint.
HARNESS_LOG = "/var/log/agent-circus/harness-alpha.log"


class FakeInvoker:
    """Records hook runs; scripted check output and exit codes."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[0] == "exec" and any("flock 9" in a for a in args):
            # hook run script; args end with [..., "sh", <hook>, <mode>]
            hook = args[-2]
            self.behavior.setdefault("hook_runs", []).append((hook, args[-1], kwargs))
            rc = self.behavior.get("hook_rcs", {}).get(hook, 0)
            return SimpleNamespace(returncode=rc, stdout="", stderr="")
        if args[0] == "exec":
            # The hook check script: answer with the scripted output.
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("check_stdout", ""),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


def _selection_with_startup_hooks(tmp_path: Path, names: list[str]):
    """Write project harness definitions with startup hooks and select them.

    :param tmp_path: Workspace directory; the definitions live below its
        ``.agent-circus/harnesses`` folder.
    :param names: Harness names, in the given (unsorted) order.
    :returns: The selection, sorted by harness name.
    """
    definitions_root = tmp_path / CONFIG_DIR_NAME / "harnesses"
    for name in names:
        write_definition(
            definitions_root,
            name,
            STARTUP_TOML.format(name=name, required="false"),
            files={"startup.sh": f"echo {name}\n"},
        )
    config = parse_config({"harnesses": {"enabled": names}})
    return select_harnesses(config.harnesses, tmp_path)


def test_is_hook_name_accepts_harness_hooks_and_rejects_others():
    assert is_hook_name("provision")
    assert is_hook_name("startup")
    assert is_hook_name("harness-pi")
    assert not is_hook_name("harness-")
    assert not is_hook_name("harness-Bad")
    assert not is_hook_name("other")


def test_run_script_passes_sh_syntax_check():
    script = build_run_script()
    result = subprocess.run(
        ["sh", "-n", "-c", script], check=False, capture_output=True
    )
    assert result.returncode == 0, result.stderr.decode()


def test_run_script_keeps_boot_id_for_failed_harness_hook():
    script = build_run_script()
    # The case line accepts the harness hook names.
    assert "provision|startup|harness-*" in script
    # A failed harness hook stores its key (the boot id), so it does not
    # run again in the same boot.
    assert '[ "$hook" != provision ]' in script
    assert '[ "$hook" = startup ]' not in script


def test_harness_hooks_run_before_project_hooks_in_name_order(tmp_path):
    selection = _selection_with_startup_hooks(tmp_path, ["beta", "alpha"])
    config = parse_config({"hooks": {"startup": "echo project"}})
    FakeInvoker.behavior = {"check_stdout": "startup due\n"}
    invoker = cast(MsbInvoker, FakeInvoker(Path("/fake")))
    ok = asyncio.run(
        cli_module._ensure_hooks(
            cli_module._guest_exec("sbx", invoker, CallsGateway(invoker.run)),
            cli_module._guest_exec_pass_through(
                "sbx", invoker, CallsGateway(invoker.run)
            ),
            config,
            "sbx",
            tmp_path,
            selection,
            run_provision=True,
            quiet=False,
        )
    )
    assert ok
    runs = [hook for hook, _, _ in FakeInvoker.behavior["hook_runs"]]
    assert runs == ["harness-alpha", "harness-beta", "startup"]


def test_harness_hook_runs_without_project_hooks(tmp_path):
    selection = _selection_with_startup_hooks(tmp_path, ["alpha"])
    config = parse_config({})
    FakeInvoker.behavior = {}
    invoker = cast(MsbInvoker, FakeInvoker(Path("/fake")))
    ok = asyncio.run(
        cli_module._ensure_hooks(
            cli_module._guest_exec("sbx", invoker, CallsGateway(invoker.run)),
            cli_module._guest_exec_pass_through(
                "sbx", invoker, CallsGateway(invoker.run)
            ),
            config,
            "sbx",
            tmp_path,
            selection,
            run_provision=True,
            quiet=False,
        )
    )
    assert ok
    assert [hook for hook, _, _ in FakeInvoker.behavior["hook_runs"]] == [
        "harness-alpha"
    ]


def test_required_harness_hook_failure_stops(tmp_path):
    definitions_root = tmp_path / CONFIG_DIR_NAME / "harnesses"
    write_definition(
        definitions_root,
        "alpha",
        STARTUP_TOML.format(name="alpha", required="true"),
        files={"startup.sh": "echo alpha\n"},
    )
    config = parse_config({"harnesses": {"enabled": ["alpha"]}})
    selection = select_harnesses(config.harnesses, tmp_path)
    FakeInvoker.behavior = {"hook_rcs": {"harness-alpha": 1}}
    invoker = cast(MsbInvoker, FakeInvoker(Path("/fake")))
    ok = asyncio.run(
        cli_module._ensure_hooks(
            cli_module._guest_exec("sbx", invoker, CallsGateway(invoker.run)),
            cli_module._guest_exec_pass_through(
                "sbx", invoker, CallsGateway(invoker.run)
            ),
            config,
            "sbx",
            tmp_path,
            selection,
            run_provision=True,
            quiet=False,
        )
    )
    assert not ok


def test_harness_hook_failure_names_guest_log(tmp_path, caplog):
    selection = _selection_with_startup_hooks(tmp_path, ["alpha"])
    config = parse_config({})
    FakeInvoker.behavior = {"hook_rcs": {"harness-alpha": 1}}
    invoker = cast(MsbInvoker, FakeInvoker(Path("/fake")))
    with caplog.at_level(logging.WARNING, logger="agent_circus.cli"):
        asyncio.run(
            cli_module._ensure_hooks(
                cli_module._guest_exec("sbx", invoker, CallsGateway(invoker.run)),
                cli_module._guest_exec_pass_through(
                    "sbx", invoker, CallsGateway(invoker.run)
                ),
                config,
                "sbx",
                tmp_path,
                selection,
                run_provision=True,
                quiet=False,
            )
        )
    assert any(HARNESS_LOG in message for message in caplog.messages)
    assert "agent-circus hook logs" not in "\n".join(caplog.messages)


def _write_setting_harness(tmp_path: Path, name: str, extra_toml: str) -> None:
    write_definition(
        tmp_path / CONFIG_DIR_NAME / "harnesses",
        name,
        MINIMAL_HARNESS_TOML.format(name=name)
        + extra_toml
        + """
[hooks.startup]
file = "startup.sh"
required = false
""",
        files={"startup.sh": f"echo {name}\n"},
    )


def _run_ensure_hooks_with_settings(
    tmp_path: Path,
    config_data,
    environ: dict[str, str] | None = None,
    *,
    check_stdout: str = "startup due\n",
    hook_rcs: dict[str, int] | None = None,
):
    parsed = parse_config(config_data)
    selection = select_harnesses(parsed.harnesses, tmp_path)
    config = with_harnesses(parsed, selection)
    values, missing = resolve_harness_settings(
        config.harnesses, selection, environ or {}
    )
    FakeInvoker.behavior = {"check_stdout": check_stdout}
    if hook_rcs is not None:
        FakeInvoker.behavior["hook_rcs"] = hook_rcs
    invoker = cast(MsbInvoker, FakeInvoker(Path("/fake")))
    gateway = CallsGateway(invoker.run, FakeInvoker.behavior)
    sandbox = sandbox_name_for_workspace(tmp_path)
    ok = asyncio.run(
        cli_module._ensure_hooks(
            cli_module._guest_exec(sandbox, invoker, gateway),
            cli_module._guest_exec_pass_through(sandbox, invoker, gateway),
            config,
            sandbox,
            tmp_path,
            selection,
            run_provision=True,
            quiet=False,
            setting_values=values,
            missing_settings=missing,
            proxy_port=resolve_proxy_port(None),
        )
    )
    hook_calls = [
        (command, env)
        for command, env in zip(gateway.exec_calls, gateway.exec_envs)
        if env is not None and "CIRCUS_HOOK_B64" in env
    ]
    return ok, hook_calls, FakeInvoker.behavior


@contextlib.contextmanager
def _capture_cli_debug_records():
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


def test_harness_startup_hook_gets_only_own_setting_values(tmp_path):
    _write_setting_harness(
        tmp_path,
        "alpha",
        """[settings.alpha_token]
description = "Alpha token"
host_env = "ALPHA_TOKEN"

[settings.unused]
description = "No value"
""",
    )
    _write_setting_harness(
        tmp_path,
        "beta",
        """[settings.beta_token]
description = "Beta token"
host_env = "BETA_TOKEN"
""",
    )
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(
        tmp_path,
        {"harnesses": {"enabled": ["alpha", "beta"]}},
        {"ALPHA_TOKEN": "alpha-value", "BETA_TOKEN": "beta-value"},
    )
    assert ok
    env_by_hook = {command[-2]: env for command, env in hook_calls}
    alpha_env = env_by_hook["harness-alpha"]
    assert alpha_env["HARNESS_SETTING_ALPHA_TOKEN"] == "alpha-value"
    assert "HARNESS_SETTING_UNUSED" not in alpha_env
    assert "HARNESS_SETTING_BETA_TOKEN" not in alpha_env
    beta_env = env_by_hook["harness-beta"]
    assert beta_env["HARNESS_SETTING_BETA_TOKEN"] == "beta-value"
    assert "HARNESS_SETTING_ALPHA_TOKEN" not in beta_env


def test_harness_setting_value_with_special_characters_stays_literal(tmp_path):
    _write_setting_harness(
        tmp_path,
        "alpha",
        """[settings.password]
description = "Password"
""",
    )
    value = "$HOME 'single' \"double\" space\nline"
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(
        tmp_path,
        {
            "harnesses": {
                "enabled": ["alpha"],
                "alpha": {"settings": {"password": value}},
            }
        },
    )
    assert ok
    ((command, env),) = hook_calls
    assert env["HARNESS_SETTING_PASSWORD"] == value
    assert all(value not in arg for arg in command)


def test_project_hook_does_not_get_harness_setting_values(tmp_path):
    _write_setting_harness(
        tmp_path,
        "alpha",
        """[settings.model]
description = "Model name"
""",
    )
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(
        tmp_path,
        {
            "harnesses": {
                "enabled": ["alpha"],
                "alpha": {"settings": {"model": "model-value"}},
            },
            "hooks": {"startup": "echo project"},
        },
    )
    assert ok
    env_by_hook = {command[-2]: env for command, env in hook_calls}
    assert env_by_hook["harness-alpha"]["HARNESS_SETTING_MODEL"] == "model-value"
    assert not any(key.startswith("HARNESS_SETTING_") for key in env_by_hook["startup"])


def test_project_env_cannot_replace_harness_setting_variable(tmp_path):
    _write_setting_harness(
        tmp_path,
        "alpha",
        """[settings.model]
description = "Model name"
""",
    )
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(
        tmp_path,
        {
            "env": {"HARNESS_SETTING_MODEL": "$HOME/project-model"},
            "harnesses": {
                "enabled": ["alpha"],
                "alpha": {"settings": {"model": "setting-model"}},
            },
        },
    )
    assert ok
    ((command, env),) = hook_calls
    assert env["HARNESS_SETTING_MODEL"] == "setting-model"
    assert all("$HOME/project-model" not in arg for arg in command)


def test_harness_hook_is_skipped_when_required_setting_is_missing(tmp_path, caplog):
    _write_setting_harness(
        tmp_path,
        "alpha",
        """[settings.model]
description = "Model name"
required = true
""",
    )
    with caplog.at_level(logging.WARNING, logger="agent_circus.cli"):
        ok, hook_calls, behavior = _run_ensure_hooks_with_settings(
            tmp_path, {"harnesses": {"enabled": ["alpha"]}}
        )
    assert ok
    assert hook_calls == []
    assert "harness-alpha" not in [
        hook for hook, _mode, _kwargs in behavior.get("hook_runs", [])
    ]
    assert any(
        "Skipping the harness-alpha hook" in record.getMessage()
        for record in caplog.records
    )


def test_secret_setting_not_in_debug_logs_or_output_when_hook_fails(
    tmp_path, monkeypatch
):
    _write_setting_harness(
        tmp_path,
        "alpha",
        """[settings.token]
description = "Secret token"
host_env = "ALPHA_SECRET"
""",
    )
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text('[harnesses]\nenabled = ["alpha"]\n')
    secret = 'super-secret-$HOME"quote space\nline'
    monkeypatch.setenv("ALPHA_SECRET", secret)

    class FailingHookInvoker:
        calls: ClassVar[list] = []

        def __init__(self, binary: Path) -> None:
            self.binary = binary

        def run(self, args, **kwargs):
            FailingHookInvoker.calls.append(args)
            if args[0] == "list":
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")
            if args[0] == "inspect":
                return SimpleNamespace(returncode=0, stdout='{"config": {}}', stderr="")
            if args[0] == "exec" and any("flock 9" in a for a in args):
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FailingHookInvoker)
    gateway = CallsGateway(FailingHookInvoker(Path("/fake")).run)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)

    with _capture_cli_debug_records() as records:
        result = runner.invoke(
            cli_module.app,
            ["--log-level", "DEBUG", "up", "--workspace", str(tmp_path)],
        )

    assert result.exit_code == 0
    assert secret not in result.output
    assert secret not in str(result.exception)
    assert secret not in "\n".join(record.getMessage() for record in records)
    assert all(secret not in arg for call in FailingHookInvoker.calls for arg in call)
    hook_envs = [env for env in gateway.exec_envs if env and "CIRCUS_HOOK_B64" in env]
    assert any(env.get("HARNESS_SETTING_TOKEN") == secret for env in hook_envs)


def _write_daemon_hook_harness(tmp_path: Path, daemons_toml: str) -> None:
    _write_setting_harness(tmp_path, "alpha", daemons_toml)


@pytest.mark.parametrize("proxy_port", [None, "8123"])
def test_harness_daemon_url_matches_urls_output(
    tmp_path, fake_msb, monkeypatch, proxy_port
):
    if proxy_port is None:
        monkeypatch.delenv("AGENT_CIRCUS_PROXY_PORT", raising=False)
    else:
        monkeypatch.setenv("AGENT_CIRCUS_PROXY_PORT", proxy_port)
    _write_daemon_hook_harness(
        tmp_path,
        """[[daemons]]
name = "web-api"
command = ["run"]
port = 4096
""",
    )
    config_data = {"harnesses": {"enabled": ["alpha"]}}
    config_dir = tmp_path / CONFIG_DIR_NAME
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text('[harnesses]\nenabled = ["alpha"]\n')

    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(tmp_path, config_data)

    assert ok
    ((command, env),) = hook_calls
    url = env["HARNESS_DAEMON_URL_WEB_API"]
    assert all(url not in arg for arg in command)
    result = runner.invoke(
        cli_module.app,
        ["urls", "--workspace", str(tmp_path), "--format", "json"],
    )
    assert result.exit_code == 0
    rows = json.loads(result.output.splitlines()[-1])
    urls = {row["name"]: row["url"] for row in rows}
    assert urls["web-api"] == url
    port = int(proxy_port) if proxy_port is not None else 7700
    name = sandbox_name_for_workspace(tmp_path)
    assert url == f"http://web-api.{name}.localhost:{port}/"


def test_harness_daemon_url_omits_unexposed_daemons(tmp_path):
    _write_daemon_hook_harness(
        tmp_path,
        """[[daemons]]
name = "noport"
command = ["run"]

[[daemons]]
name = "hidden"
command = ["run"]
port = 4097
expose = false

[[daemons]]
name = "shown"
command = ["run"]
port = 4098
""",
    )
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(
        tmp_path, {"harnesses": {"enabled": ["alpha"]}}
    )
    assert ok
    ((_command, env),) = hook_calls
    assert "HARNESS_DAEMON_URL_SHOWN" in env
    assert "HARNESS_DAEMON_URL_NOPORT" not in env
    assert "HARNESS_DAEMON_URL_HIDDEN" not in env


def test_project_daemon_entry_can_hide_harness_daemon_url(tmp_path):
    _write_daemon_hook_harness(
        tmp_path,
        """[[daemons]]
name = "web"
command = ["run"]
port = 4096
""",
    )
    config_data = {
        "harnesses": {"enabled": ["alpha"]},
        "daemons": [
            {
                "name": "web",
                "command": ["run"],
                "port": 4096,
                "expose": False,
            }
        ],
    }
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(tmp_path, config_data)
    assert ok
    ((_command, env),) = hook_calls
    assert "HARNESS_DAEMON_URL_WEB" not in env


def test_project_daemon_entry_can_expose_portless_harness_daemon(tmp_path):
    _write_daemon_hook_harness(
        tmp_path,
        """[[daemons]]
name = "web"
command = ["run"]
""",
    )
    config_data = {
        "harnesses": {"enabled": ["alpha"]},
        "daemons": [
            {"name": "web", "command": ["run"], "port": 4096},
        ],
    }
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(tmp_path, config_data)
    assert ok
    ((_command, env),) = hook_calls
    name = sandbox_name_for_workspace(tmp_path)
    assert env["HARNESS_DAEMON_URL_WEB"] == f"http://web.{name}.localhost:7700/"


def test_project_only_daemon_gives_no_harness_daemon_url(tmp_path):
    _write_daemon_hook_harness(tmp_path, "")
    config_data = {
        "harnesses": {"enabled": ["alpha"]},
        "daemons": [
            {"name": "only-project", "command": ["run"], "port": 5000},
        ],
    }
    ok, hook_calls, _behavior = _run_ensure_hooks_with_settings(tmp_path, config_data)
    assert ok
    ((_command, env),) = hook_calls
    assert not any(key.startswith("HARNESS_DAEMON_URL_") for key in env)


def test_harness_hook_prefix_is_stable_constant():
    assert HARNESS_HOOK_PREFIX == "harness-"
