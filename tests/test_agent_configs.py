"""Tests for agent harness config handling in agent-circus.

Covers the host config-dir bind mounts (claude-code, codex), the one-way
config file copies (claude-code, pi, opencode), the Claude Code and Maki
folder trust commands, and the corresponding mount-drift warning.
"""

import asyncio
import json
import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast

import pytest
from conftest import CallsGateway
from harness_helpers import MINIMAL_HARNESS_TOML, builtin_selection, write_definition
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import (
    _ensure_agent_config_copies,
    _ensure_claude_trust,
    _ensure_maki_trust,
    _warn_on_agent_config_mount_drift,
    app,
)
from agent_circus.config import (
    AdditionalDir,
    AgentCircusConfig,
    HarnessesConfig,
)
from agent_circus.exceptions import MsbCommandError
from agent_circus.exec_ import (
    build_write_claude_trust_args,
    write_maki_trust_command,
)
from agent_circus.harness import (
    missing_harness_config_dir,
    resolve_agent_config_mounts,
    select_harnesses,
)
from agent_circus.msb import MsbInvoker
from agent_circus.sandbox import build_copy_args


def _selection(tmp_path: Path):
    """Selection of the five built-in harnesses for *tmp_path*."""
    return builtin_selection(tmp_path)


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``$HOME`` at a fresh directory so host config lookups are clean.

    :param tmp_path: Per-test temporary directory.
    :param monkeypatch: Pytest environment patch helper.
    :returns: The fake home directory.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


class RecordingInvoker:
    """Invoker double: records argv, scripts ``copy`` failures and inspect."""

    def __init__(
        self,
        *,
        fail_copy: bool = False,
        fail_copy_times: int = 0,
        fail_copy_for: tuple[str, ...] = (),
        inspect_output: str = "",
    ) -> None:
        self.calls: list[list[str]] = []
        self.fail_copy = fail_copy
        #: Number of initial ``copy`` invocations that fail (0 = never).
        #: Also bounds the failures of ``fail_copy_for`` copies, so a
        #: retry after a scripted repair succeeds.
        self.fail_copy_times = fail_copy_times
        #: Copies whose argv contains one of these strings fail.
        self.fail_copy_for = fail_copy_for
        self.inspect_output = inspect_output

    def _copy_should_fail(self, args: list) -> bool:
        """Return whether this copy fails, consuming a bounded attempt.

        :param args: The recorded argv of the copy call.
        :returns: ``True`` when the fake raises for this copy.
        """
        if self.fail_copy:
            return True
        targeted = any(
            needle in str(arg) for arg in args for needle in self.fail_copy_for
        )
        if not (targeted or self.fail_copy_times > 0):
            return False
        if self.fail_copy_times > 0:
            self.fail_copy_times -= 1
            return True
        return False

    def run(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == "copy" and self._copy_should_fail(args):
            raise MsbCommandError("msb copy failed", returncode=1)
        return SimpleNamespace(returncode=0, stdout=self.inspect_output, stderr="")


def test_build_copy_args_targets_guest_by_name():
    args = build_copy_args("agents-demo", "/host/file.json", "/root/file.json")
    assert args == ["copy", "-q", "/host/file.json", "agents-demo:/root/file.json"]


def test_resolve_agent_config_mounts_skips_missing_dir_silently(
    tmp_path, isolated_home, caplog
):
    with caplog.at_level(logging.DEBUG):
        mounts = resolve_agent_config_mounts(_selection(tmp_path))
    assert mounts == []
    assert "skipping" in caplog.text
    assert "claude-code" in caplog.text
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_missing_harness_config_dir_reports_claude_without_folder(
    tmp_path, isolated_home
):
    result = missing_harness_config_dir(["claude"], _selection(tmp_path))
    assert result is not None
    harness, host_dir = result
    assert harness == "claude-code"
    assert host_dir == isolated_home / ".claude"


def test_missing_harness_config_dir_ignores_existing_folder(tmp_path, isolated_home):
    (isolated_home / ".claude").mkdir()
    assert missing_harness_config_dir(["claude"], _selection(tmp_path)) is None


def test_missing_harness_config_dir_ignores_other_commands(tmp_path, isolated_home):
    assert missing_harness_config_dir(["bash"], _selection(tmp_path)) is None
    assert missing_harness_config_dir([], _selection(tmp_path)) is None


def test_missing_harness_config_dir_uses_command_basename(tmp_path, isolated_home):
    result = missing_harness_config_dir(
        ["/usr/local/bin/codex-acp"], _selection(tmp_path)
    )
    assert result is not None
    harness, host_dir = result
    assert harness == "codex"
    assert host_dir == isolated_home / ".codex"


def test_missing_harness_config_dir_ignores_harness_without_config_mounts(
    tmp_path, isolated_home
):
    """pi owns command links but has no config mounts; a missing ~/.pi is fine."""
    assert missing_harness_config_dir(["pi"], _selection(tmp_path)) is None


def test_missing_harness_config_dir_ignores_unselected_harness(tmp_path, isolated_home):
    """A harness that is not selected is not checked, even when it owns a command."""
    selection = select_harnesses(
        HarnessesConfig(enabled=("claude-code", "opencode", "pi")),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )
    assert missing_harness_config_dir(["codex"], selection) is None


def test_missing_harness_config_dir_reports_second_missing_mount(
    tmp_path, isolated_home
):
    """A user definition with two config mounts reports the second mount
    when only its host folder is missing."""
    xdg = tmp_path / "xdg"
    write_definition(
        xdg / "agent-circus" / "harnesses",
        "alpha",
        MINIMAL_HARNESS_TOML.format(name="alpha") + '[commands]\nalpha = "bin/alpha"\n'
        '[[config_mounts]]\nhost = "~/.first"\nguest = "/root/.first"\n'
        '[[config_mounts]]\nhost = "~/.second"\nguest = "/root/.second"\n',
    )
    selection = select_harnesses(
        HarnessesConfig(enabled=("alpha",)),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(xdg)},
    )
    (isolated_home / ".first").mkdir()
    result = missing_harness_config_dir(
        ["alpha"], selection, {"HOME": str(isolated_home)}
    )
    assert result == ("alpha", isolated_home / ".second")


def test_resolve_agent_config_mounts_follows_selection(tmp_path, isolated_home):
    """A selection without claude-code yields no config mounts, also when
    ~/.claude exists."""
    selection = select_harnesses(
        HarnessesConfig(enabled=("pi",)),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )
    (isolated_home / ".claude").mkdir()
    assert resolve_agent_config_mounts(selection) == []


def test_resolve_agent_config_mounts_includes_existing_dirs_only(
    tmp_path, isolated_home, caplog
):
    (isolated_home / ".codex").mkdir()
    (isolated_home / ".claude").mkdir()
    with caplog.at_level(logging.WARNING):
        mounts = resolve_agent_config_mounts(_selection(tmp_path))
    assert (str(isolated_home / ".claude"), "/root/.claude") in mounts
    assert (str(isolated_home / ".codex"), "/root/.codex") in mounts
    assert "skipping" not in caplog.text


def test_ensure_agent_config_copies_copies_existing_files(tmp_path, isolated_home):
    claude_json = isolated_home / ".claude.json"
    claude_json.write_text("{}")
    settings = isolated_home / ".pi" / "agent" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    opencode = isolated_home / ".config" / "opencode" / "opencode.json"
    opencode.parent.mkdir(parents=True)
    opencode.write_text("{}")

    invoker = RecordingInvoker()

    gateway = CallsGateway(invoker.run)
    asyncio.run(
        _ensure_agent_config_copies(
            cast(MsbInvoker, invoker),
            gateway,
            "agents-demo",
            _selection(tmp_path),
        )
    )

    destinations = [call[3] for call in invoker.calls if call[0] == "copy"]
    # Name order over the selected harnesses (plan decision 8).
    assert destinations == [
        "agents-demo:/root/.claude.json",
        "agents-demo:/root/.config/opencode/opencode.json",
        "agents-demo:/root/.pi/agent/settings.json",
    ]


def test_ensure_agent_config_copies_skips_missing_host_files(tmp_path, isolated_home):
    invoker = RecordingInvoker()
    gateway = CallsGateway(invoker.run)
    asyncio.run(
        _ensure_agent_config_copies(
            cast(MsbInvoker, invoker),
            gateway,
            "agents-demo",
            _selection(tmp_path),
        )
    )
    assert invoker.calls == []


def test_ensure_agent_config_copies_warns_and_survives_failure(
    tmp_path, isolated_home, caplog
):
    settings = isolated_home / ".pi" / "agent" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")

    invoker = RecordingInvoker(fail_copy=True)
    gateway = CallsGateway(invoker.run)
    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _ensure_agent_config_copies(
                cast(MsbInvoker, invoker),
                gateway,
                "agents-demo",
                _selection(tmp_path),
            )
        )

    assert invoker.calls  # the copy was attempted
    assert "Could not copy the pi config file" in caplog.text


def test_ensure_agent_config_copies_copies_symlink_target(tmp_path, isolated_home):
    target = isolated_home / "store" / "claude.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}")
    (isolated_home / ".claude.json").symlink_to(target)

    invoker = RecordingInvoker()

    gateway = CallsGateway(invoker.run)
    asyncio.run(
        _ensure_agent_config_copies(
            cast(MsbInvoker, invoker),
            gateway,
            "agents-demo",
            _selection(tmp_path),
        )
    )

    copies = [call for call in invoker.calls if call[0] == "copy"]
    assert len(copies) == 1
    assert copies[0][2] == str(target.resolve())


def test_ensure_agent_config_copies_repairs_stale_guest_symlink(
    tmp_path, isolated_home, caplog
):
    claude_json = isolated_home / ".claude.json"
    claude_json.write_text("{}")

    invoker = RecordingInvoker(fail_copy_times=1)
    gateway = CallsGateway(invoker.run)
    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _ensure_agent_config_copies(
                cast(MsbInvoker, invoker),
                gateway,
                "agents-demo",
                _selection(tmp_path),
            )
        )

    # The copy failed once and the gateway retried it; the repair execs
    # (mkdir, symlink cleanup) ran in the guest on the way.
    execs = [call for call in invoker.calls if call[0] == "exec"]
    assert len(execs) == 2
    assert execs[0][-3:] == ["mkdir", "-p", "/root"]
    # The symlink cleanup carries the guest destination path.
    assert "/root/.claude.json" in " ".join(execs[1])
    # The retry happens inside the gateway, so one copy call covers
    # both attempts.
    assert len(gateway.copy_calls) == 1
    assert "Could not copy" not in caplog.text


def test_ensure_agent_config_copies_warns_when_retry_fails(
    tmp_path, isolated_home, caplog
):
    claude_json = isolated_home / ".claude.json"
    claude_json.write_text("{}")

    invoker = RecordingInvoker(fail_copy=True)

    gateway = CallsGateway(invoker.run)
    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _ensure_agent_config_copies(
                cast(MsbInvoker, invoker),
                gateway,
                "agents-demo",
                _selection(tmp_path),
            )
        )

    # Both copy attempts failed, so the warning fires once per file.
    assert "Could not copy the claude-code config file" in caplog.text


def test_ensure_agent_config_copies_creates_missing_guest_folder(
    tmp_path, isolated_home, caplog
):
    """A first copy into a missing guest folder is repaired and retried.

    msb copy does not create missing parent folders, so the opencode
    copy into /root/.config/opencode/ failed on every fresh sandbox
    (the base image has no such folder). The repair creates it.
    """
    opencode = isolated_home / ".config" / "opencode" / "opencode.json"
    opencode.parent.mkdir(parents=True)
    opencode.write_text("{}")

    invoker = RecordingInvoker(fail_copy_for=("opencode.json",), fail_copy_times=1)
    gateway = CallsGateway(invoker.run)
    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _ensure_agent_config_copies(
                cast(MsbInvoker, invoker),
                gateway,
                "agents-demo",
                _selection(tmp_path),
            )
        )

    # The repair creates the guest parent folder before the retry.
    execs = [call for call in invoker.calls if call[0] == "exec"]
    assert execs and execs[0][-3:] == ["mkdir", "-p", "/root/.config/opencode"]
    # The retry happens inside the gateway: one copy call covers both.
    assert len(gateway.copy_calls) == 1
    assert "Could not copy" not in caplog.text


def _inspect_output(binds: list[dict]) -> str:
    """Build a minimal ``msb inspect --format json`` payload.

    :param binds: Bind-mount entries (``type``/``host``/``guest``).
    :returns: JSON string accepted by ``parse_inspect_bind_mounts``.
    """
    return json.dumps({"config": {"mounts": binds}})


def test_warn_on_agent_config_mount_drift_warns_when_mount_missing(
    tmp_path, isolated_home, caplog
):
    (isolated_home / ".codex").mkdir()
    invoker = RecordingInvoker(inspect_output=_inspect_output([]))

    with caplog.at_level(logging.WARNING):
        _warn_on_agent_config_mount_drift(
            "agents-demo",
            _selection(tmp_path),
            invoker.run(["inspect", "agents-demo"]).stdout,
        )

    assert "Agent config directory mounts" in caplog.text


def test_warn_on_agent_config_mount_drift_passes_when_mounted(
    tmp_path, isolated_home, caplog
):
    home = isolated_home
    (home / ".codex").mkdir()
    invoker = RecordingInvoker(
        inspect_output=_inspect_output(
            [{"type": "Bind", "host": str(home / ".codex"), "guest": "/root/.codex"}]
        )
    )

    with caplog.at_level(logging.WARNING):
        _warn_on_agent_config_mount_drift(
            "agents-demo",
            _selection(tmp_path),
            invoker.run(["inspect", "agents-demo"]).stdout,
        )

    assert "Agent config directory mounts" not in caplog.text


def test_warn_on_agent_config_mount_drift_silent_without_host_dirs(
    tmp_path, isolated_home, caplog
):
    """No host config dirs: nothing expected, no drift warning."""
    with caplog.at_level(logging.WARNING):
        _warn_on_agent_config_mount_drift("agents-demo", _selection(tmp_path), "{}")
    assert "Agent config directory mounts" not in caplog.text


class LifecycleFakeInvoker:
    """Invoker double for ``up``: records argv, stubs every subcommand."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def fake_msb(monkeypatch: pytest.MonkeyPatch):
    """Patch the CLI invoker and version probe for ``up`` runs."""
    LifecycleFakeInvoker.behavior = {"calls": []}
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", LifecycleFakeInvoker)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    fake_gateway = CallsGateway(
        LifecycleFakeInvoker(Path("/fake")).run, LifecycleFakeInvoker.behavior
    )
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: fake_gateway)
    LifecycleFakeInvoker.behavior["gateway"] = fake_gateway
    return LifecycleFakeInvoker.behavior


runner = CliRunner()


def test_up_boots_with_agent_config_dir_mounts(isolated_home, fake_msb):
    """Existing harness config dirs are added as rw bind mounts at boot."""
    (isolated_home / ".codex").mkdir()
    workspace = isolated_home / "project"
    workspace.mkdir()

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    mounts = fake_msb["gateway"].boot_calls[0]["mounts"]
    assert (str(workspace), "/workspace", False) in mounts
    assert (str(isolated_home / ".codex"), "/root/.codex", False) in mounts


def _calls_contain(calls: list[list[str]], marker: str) -> bool:
    """Return whether one recorded argv contains *marker*."""
    return any(marker in " ".join(call) for call in calls)


def _write_project_config(workspace: Path, enabled: list[str]) -> None:
    """Write a project config that selects the given harnesses."""
    config_dir = workspace / ".agent-circus"
    config_dir.mkdir(parents=True)
    names = ", ".join(f'"{name}"' for name in enabled)
    (config_dir / "config.toml").write_bytes(
        f"[harnesses]\nenabled = [{names}]\n".encode()
    )


def test_up_skips_pi_trust_when_pi_is_not_selected(
    tmp_path: Path, isolated_home, fake_msb
):
    """A selection without pi does not run the pi trust helper."""
    workspace = isolated_home / "project"
    workspace.mkdir()
    _write_project_config(workspace, ["claude-code", "codex", "opencode"])

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert not _calls_contain(calls, "trust.json")
    assert _calls_contain(calls, "hasTrustDialogAccepted")
    assert _calls_contain(calls, "app-server-daemon")


def test_up_skips_claude_trust_when_claude_code_is_not_selected(
    tmp_path: Path, isolated_home, fake_msb
):
    """A selection without claude-code does not run the Claude trust helper."""
    workspace = isolated_home / "project"
    workspace.mkdir()
    _write_project_config(workspace, ["codex", "opencode", "pi"])

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert not _calls_contain(calls, "hasTrustDialogAccepted")
    assert _calls_contain(calls, "trust.json")
    assert _calls_contain(calls, "app-server-daemon")


def test_up_skips_codex_repair_when_codex_is_not_selected(
    tmp_path: Path, isolated_home, fake_msb
):
    """A selection without codex does not run the codex daemon repair."""
    workspace = isolated_home / "project"
    workspace.mkdir()
    _write_project_config(workspace, ["claude-code", "opencode", "pi"])

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert not _calls_contain(calls, "app-server-daemon")
    assert _calls_contain(calls, "trust.json")
    assert _calls_contain(calls, "hasTrustDialogAccepted")


def test_up_runs_trust_helpers_with_default_selection(
    tmp_path: Path, isolated_home, fake_msb
):
    """The default selection runs all three trust and repair helpers."""
    workspace = isolated_home / "project"
    workspace.mkdir()

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    assert _calls_contain(calls, "trust.json")
    assert _calls_contain(calls, "hasTrustDialogAccepted")
    assert _calls_contain(calls, "app-server-daemon")


def test_up_skips_maki_trust_when_maki_is_not_selected(
    tmp_path: Path, isolated_home, fake_msb
):
    """A selection without maki does not run any guest trust command."""
    workspace = isolated_home / "project"
    workspace.mkdir()
    _write_project_config(workspace, ["claude-code", "codex", "opencode", "pi"])

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    assert not _calls_contain(fake_msb["calls"], "maki trust add")


def test_up_runs_maki_trust_when_maki_is_selected(
    tmp_path: Path, isolated_home, fake_msb
):
    """A selection with maki trusts the guest work directories."""
    (isolated_home / ".local" / "state" / "maki" / "auth").mkdir(parents=True)
    workspace = isolated_home / "project"
    workspace.mkdir()
    _write_project_config(workspace, ["maki"])

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 0
    calls = fake_msb["calls"]
    trust_calls = [
        call
        for call in calls
        if call[0] == "exec" and any("maki trust add" in arg for arg in call)
    ]
    assert len(trust_calls) == 1
    assert "/workspace" in trust_calls[0]


def test_up_reports_broken_harness_definition_before_side_effects(
    tmp_path: Path, isolated_home, fake_msb
):
    """A broken project definition stops `up` with exit code 1 and no boot."""
    workspace = isolated_home / "project"
    broken = workspace / ".agent-circus" / "harnesses" / "pi"
    broken.mkdir(parents=True)
    (broken / "harness.toml").write_bytes(b"name = ")

    result = runner.invoke(app, ["up", "--workspace", str(workspace)])

    assert result.exit_code == 1
    assert "Error:" in result.output
    assert not [call for call in fake_msb["calls"] if call[0] in ("run", "start")]


def _run_claude_trust_script(
    home: Path, dirs: list[str]
) -> subprocess.CompletedProcess[str]:
    """Run the generated trust script with Node.js against a fake ``$HOME``."""
    args = build_write_claude_trust_args("agents-demo", dirs)
    assert args[:6] == ["exec", "agents-demo", "--", "node", "-e", args[5]]
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/local/bin"}
    return subprocess.run(
        ["node", "-e", args[5]], env=env, capture_output=True, text=True, check=False
    )


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


@needs_node
def test_claude_trust_script_creates_missing_state_file(tmp_path):
    result = _run_claude_trust_script(tmp_path, ["/workspace", "/workspaces/lib"])

    assert result.returncode == 0, result.stderr
    state_file = tmp_path / ".claude.json"
    assert json.loads(state_file.read_text()) == {
        "projects": {
            "/workspace": {"hasTrustDialogAccepted": True},
            "/workspaces/lib": {"hasTrustDialogAccepted": True},
        }
    }
    assert state_file.stat().st_mode & 0o777 == 0o600


@needs_node
def test_claude_trust_script_preserves_existing_state(tmp_path):
    (tmp_path / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "projects": {
                    "/host/repo": {},
                    "/workspace": {"allowedTools": ["Bash"]},
                },
            }
        )
    )

    result = _run_claude_trust_script(tmp_path, ["/workspace", "/tmp/a'b\"c $HOME"])

    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / ".claude.json").read_text()) == {
        "hasCompletedOnboarding": True,
        "projects": {
            "/host/repo": {},
            "/workspace": {"allowedTools": ["Bash"], "hasTrustDialogAccepted": True},
            "/tmp/a'b\"c $HOME": {"hasTrustDialogAccepted": True},
        },
    }


@needs_node
def test_claude_trust_script_leaves_invalid_state_untouched(tmp_path):
    (tmp_path / ".claude.json").write_text("not json")

    result = _run_claude_trust_script(tmp_path, ["/workspace"])

    assert result.returncode != 0
    assert (tmp_path / ".claude.json").read_text() == "not json"


def test_build_write_claude_trust_args_rejects_empty_dirs():
    with pytest.raises(ValueError, match="at least one directory"):
        build_write_claude_trust_args("agents-demo", [])


def _config_with_additional_dir() -> AgentCircusConfig:
    return AgentCircusConfig(
        additional_dirs=(AdditionalDir(path="/host/lib", name="lib"),)
    )


def test_ensure_claude_trust_trusts_workdir_and_additional_dirs():
    invoker = RecordingInvoker()
    CallsGateway(invoker.run)

    guest_exec = cli_module._guest_exec(
        "agents-demo", cast(MsbInvoker, invoker), CallsGateway(invoker.run)
    )
    asyncio.run(
        _ensure_claude_trust(
            guest_exec,
            _config_with_additional_dir(),
            "agents-demo",
            Path("/host/ws"),
        )
    )

    assert invoker.calls == [
        build_write_claude_trust_args("agents-demo", ["/workspace", "/workspaces/lib"])
    ]


def test_ensure_claude_trust_warns_on_failure(caplog):
    class FailingInvoker:
        def run(self, args, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="node: not found")

    invoker = FailingInvoker()
    with caplog.at_level(logging.WARNING):
        guest_exec = cli_module._guest_exec(
            "agents-demo",
            cast(MsbInvoker, invoker),
            CallsGateway(invoker.run),
        )
        asyncio.run(
            _ensure_claude_trust(
                guest_exec,
                AgentCircusConfig(),
                "agents-demo",
                Path("/host/ws"),
            )
        )

    assert "Could not pre-trust" in caplog.text
    assert "node: not found" in caplog.text


def test_write_maki_trust_command_rejects_empty_dirs() -> None:
    with pytest.raises(ValueError, match="at least one directory"):
        write_maki_trust_command([])


def test_write_maki_trust_command_deduplicates_and_keeps_special_paths() -> None:
    dirs = ["/workspace", "/tmp/a b", "/tmp/a'b\"c", "/workspace"]

    command = write_maki_trust_command(dirs)

    assert command[:2] == ["sh", "-c"]
    assert command[2].splitlines() == [
        "rc=0",
        "for dir do",
        '    maki trust add "$dir" --yes >/dev/null || rc=1',
        "done",
        'exit "$rc"',
    ]
    assert command[3] == "sh"
    assert command[4:] == ["/workspace", "/tmp/a b", "/tmp/a'b\"c"]


def test_write_maki_trust_command_continues_after_one_folder_fails(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "maki.log"
    stub = bin_dir / "maki"
    stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$3" >> "$MAKI_LOG"\n'
        'if [ "$3" = "/tmp/bad folder" ]; then\n'
        '    echo "cannot trust" >&2\n'
        "    exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    dirs = [
        "/workspace",
        "/tmp/a b",
        "/tmp/a'b\"c",
        "/tmp/bad folder",
        "/workspaces/lib",
    ]
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "MAKI_LOG": str(log),
    }

    result = subprocess.run(
        write_maki_trust_command(dirs),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "cannot trust" in result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == dirs


def test_ensure_maki_trust_trusts_workdir_and_additional_dirs() -> None:
    config = AgentCircusConfig(
        additional_dirs=(
            AdditionalDir(path="/host/lib", name="a b"),
            AdditionalDir(path="/host/quote", name="a'b\"c"),
        )
    )
    invoker = RecordingInvoker()
    guest_exec = cli_module._guest_exec(
        "agents-demo", cast(MsbInvoker, invoker), CallsGateway(invoker.run)
    )

    asyncio.run(_ensure_maki_trust(guest_exec, config, "agents-demo", Path("/host/ws")))

    expected_dirs = ["/workspace", "/workspaces/a b", "/workspaces/a'b\"c"]
    assert invoker.calls == [
        ["exec", "agents-demo", "--", *write_maki_trust_command(expected_dirs)]
    ]


def test_ensure_maki_trust_warns_once_on_failure(caplog) -> None:
    class FailingInvoker:
        def run(self, args, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="maki: not found")

    invoker = FailingInvoker()
    with caplog.at_level(logging.WARNING):
        guest_exec = cli_module._guest_exec(
            "agents-demo",
            cast(MsbInvoker, invoker),
            CallsGateway(invoker.run),
        )
        asyncio.run(
            _ensure_maki_trust(
                guest_exec,
                AgentCircusConfig(),
                "agents-demo",
                Path("/host/ws"),
            )
        )

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Could not pre-trust" in caplog.text
    assert "Maki" in caplog.text
    assert "maki: not found" in caplog.text
