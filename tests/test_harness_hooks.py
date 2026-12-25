"""Tests for the harness startup hooks (hook names, runner, lifecycle)."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast

from conftest import CallsGateway
from harness_helpers import write_definition
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.config import CONFIG_DIR_NAME, parse_config
from agent_circus.harness import select_harnesses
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


def test_harness_hook_prefix_is_stable_constant():
    assert HARNESS_HOOK_PREFIX == "harness-"
