"""Tests for the skills installer module (sandbox boot, exec, cleanup)."""

import fcntl
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast

import pytest

from agent_circus import skills_installer
from agent_circus.base_image import StoredBase
from agent_circus.config import AgentCircusConfig, ImageConfig, SkillsConfig
from agent_circus.exceptions import MsbCommandError, OciError
from agent_circus.msb import MsbInvoker
from agent_circus.skills_installer import InstallerError, run_skills_installer


def _fake_base(tmp_path: Path) -> StoredBase:
    """Return a stored base without touching the registry.

    :param tmp_path: Per-test temporary directory.
    :returns: The fake stored base with a fixed manifest digest.
    """
    from agent_circus.oci.reference import parse_reference
    from agent_circus.oci.registry import PulledImage
    from agent_circus.oci.state import parse_image_api

    return StoredBase(
        image=PulledImage(
            reference=parse_reference("ghcr.io/embedded-focus/agent-circus-base:1"),
            manifest_digest="sha256:" + "ab" * 32,
            platform="linux/amd64",
            config_digest="sha256:" + "cd" * 32,
            config={},
            layer_digests=(),
            layer_media_types=(),
        ),
        image_api=parse_image_api("1.0.0"),
        pulled=False,
    )


class FakeInvoker:
    """Records invocations; scripted per-subcommand behavior for skills."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        script = self.behavior
        if args[0] == "image" and args[1] == "inspect":
            returncode = script.get("image_rc", 0)
            return SimpleNamespace(returncode=returncode, stdout="", stderr="")
        if args[0] == "list":
            entry = script.get("installer_entry")
            payload = [entry] if entry else []
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[0] == "run" and "run_error" in script:
            raise script["run_error"]
        if args[0] == "exec":
            return SimpleNamespace(
                returncode=script.get("exec_rc", 0), stdout="", stderr=""
            )
        if (
            args[0] == "remove"
            and kwargs.get("check", True)
            and script.get("remove_fails")
        ):
            raise MsbCommandError("remove failed", returncode=1, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def installer(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Set up a fake invoker, a store under XDG_DATA_HOME and fake exec.

    :param tmp_path: Per-test temporary directory.
    :param monkeypatch: Pytest environment patch helper.
    :returns: ``(FakeInvoker.behavior, config, store)`` tuple.
    """
    FakeInvoker.behavior = {}
    store = tmp_path / "xdg-data" / "agent-circus" / "system-skills"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setattr(skills_installer, "MsbInvoker", FakeInvoker)
    from conftest import CallsGateway

    gateway = CallsGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior)
    monkeypatch.setattr(skills_installer, "create_gateway", lambda binary: gateway)
    FakeInvoker.behavior["gateway"] = gateway
    # A stored base without the network: the installer boots from it.
    monkeypatch.setattr(
        skills_installer,
        "ensure_stored_base",
        lambda *args, **kwargs: _fake_base(tmp_path),
    )
    config = AgentCircusConfig(
        image=ImageConfig(), skills=SkillsConfig(store=str(store))
    )
    FakeInvoker.behavior["calls"] = []
    # Record which exec mode the installer picked (attach on a host
    # terminal, a piped session otherwise).
    exec_modes: list[str] = []
    FakeInvoker.behavior["exec_modes"] = exec_modes
    original_attach = gateway.attach
    original_exec_piped = gateway.exec_piped

    async def spy_attach(name, command, **kwargs):
        exec_modes.append("attach")
        return await original_attach(name, command, **kwargs)

    async def spy_exec_piped(name, command, **kwargs):
        exec_modes.append("exec_piped")
        return await original_exec_piped(name, command, **kwargs)

    monkeypatch.setattr(gateway, "attach", spy_attach)
    monkeypatch.setattr(gateway, "exec_piped", spy_exec_piped)
    return FakeInvoker.behavior, config, store


def _kinds(calls: list[list]) -> list[str]:
    """Return the subcommand of each recorded call (binary argv aware).

    :param calls: Recorded argv lists (invoker calls and full exec argv).
    :returns: Subcommand names ("exec" for the full exec argv).
    """
    return [c[1] if str(c[0]) == "/fake" else c[0] for c in calls]


def _gateway_kinds(behavior: dict) -> list[str]:
    """Return the gateway operation kinds in the order they ran.

    The gateway fake records the boot, exec, and remove calls in
    separate lists, but each call also lands in the invoker's argv
    record; this helper reads that record the way the sdk path wrote it
    (``run``/``exec``/``remove`` argv).

    :param behavior: Behavior dict of the installer fixture.
    :returns: Subcommand names in run order.
    """
    return [c[0] for c in behavior["calls"] if c and isinstance(c[0], str)]


def test_installer_happy_path_boots_mounts_and_removes(installer) -> None:
    """inspect, list, run, exec and remove run in that order."""
    behavior, config, store = installer
    rc = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
    )
    assert rc == 0
    kinds = _kinds(behavior["calls"])
    assert kinds == ["image", "list", "run", "exec", "remove"]
    boot = behavior["gateway"].boot_calls[0]
    # The installer sandbox boots from the stored base tag.
    assert boot["image"] == "localhost/agent-circus-base:abababababab"
    assert boot["name"] == "circus-skills"
    assert (f"{store / '.agents'}", "/root/.agents", False) in boot["mounts"]
    assert boot["network_mode"] == config.network.mode
    assert boot["env"] == {
        "DISABLE_TELEMETRY": "1",
        "DO_NOT_TRACK": "1",
    }
    assert boot["workdir"] == "/root"


def test_installer_exec_receives_built_command(installer) -> None:
    """The forwarded exec argv ends with the built skills command."""
    behavior, config, _store = installer
    run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
    )
    # The interactive skills run is the installer's one exec call; its
    # argv ends with the built command after the `--` separator.
    exec_argv = next(c for c in behavior["calls"] if c[:1] == ["exec"])
    assert exec_argv[-5:] == ["--", "skills", "add", "-g", "owner/repo"]


def test_installer_propagates_skills_exit_code(installer) -> None:
    """A failing skills CLI exit code is returned; remove still runs."""
    behavior, config, _store = installer
    behavior["exec_rc"] = 3
    rc = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["list"]
    )
    assert rc == 3
    assert behavior["calls"][-1][0] == "remove"


def test_installer_removes_sandbox_on_keyboard_interrupt(
    installer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C during the skills run still removes the installer sandbox."""

    async def raise_interrupt(name, command, **kwargs):
        raise KeyboardInterrupt

    behavior, config, _store = installer
    monkeypatch.setattr(behavior["gateway"], "attach", raise_interrupt)
    monkeypatch.setattr(behavior["gateway"], "exec_piped", raise_interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
        )
    assert behavior["calls"][-1][0] == "remove"


def test_installer_removes_stopped_installer_before_boot(installer) -> None:
    """A stopped installer sandbox is removed, then the boot runs."""
    behavior, config, _store = installer
    behavior["installer_entry"] = {"name": "circus-skills", "status": "Stopped"}
    rc = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
    )
    assert rc == 0
    kinds = _kinds(behavior["calls"])
    assert kinds == ["image", "list", "remove", "run", "exec", "remove"]


def test_installer_removes_running_leftover_before_boot(installer) -> None:
    """With the lock held, even a running leftover is removed, then booted."""
    behavior, config, _store = installer
    behavior["installer_entry"] = {"name": "circus-skills", "status": "Running"}
    rc = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
    )
    assert rc == 0
    kinds = _kinds(behavior["calls"])
    assert kinds == ["image", "list", "remove", "run", "exec", "remove"]


def test_installer_fails_cleanly_when_lock_cannot_be_opened(
    installer, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unusable state directory gives an InstallerError, no traceback."""
    behavior, config, _store = installer
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocker))
    with pytest.raises(InstallerError) as excinfo:
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
        )
    assert excinfo.value.exit_code == 1
    assert "cannot open the installer lock" in str(excinfo.value)
    assert not [c for c in behavior["calls"] if c[0] != "image"]


def test_installer_fails_when_base_pull_fails(installer, monkeypatch) -> None:
    """A failing base pull fails with exit 1 and never boots a sandbox."""
    behavior, config, _store = installer

    def failing_base(*args, **kwargs):
        raise OciError("the registry is unreachable")

    monkeypatch.setattr(skills_installer, "ensure_stored_base", failing_base)
    with pytest.raises(InstallerError) as excinfo:
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
        )
    assert excinfo.value.exit_code == 1
    assert "the registry is unreachable" in str(excinfo.value)
    assert "build" not in str(excinfo.value)
    assert "run" not in _kinds(behavior["calls"])


def test_installer_rejects_unknown_subcommand(installer) -> None:
    """A project-scoped subcommand fails with exit code 2 and no msb use."""
    behavior, config, _store = installer
    with pytest.raises(InstallerError) as excinfo:
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["init"]
        )
    assert excinfo.value.exit_code == 2
    # Only the base-load probe may have run; no sandbox command.
    assert not [c for c in behavior["calls"] if c[0] != "image"]


def test_installer_removes_sandbox_when_boot_fails(installer) -> None:
    """A failed boot exits with 1 and still removes."""
    behavior, config, _store = installer
    behavior["run_error"] = MsbCommandError("boot failed", returncode=1, stderr="")
    with pytest.raises(InstallerError) as excinfo:
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
        )
    assert excinfo.value.exit_code == 1
    assert _kinds(behavior["calls"]) == ["image", "list", "run", "remove"]
    assert "cannot boot the installer sandbox" in str(excinfo.value)


def test_installer_removes_sandbox_on_interrupt_during_boot(installer) -> None:
    """Ctrl-C during the boot still removes the installer sandbox."""
    behavior, config, _store = installer
    behavior["run_error"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
        )
    assert _kinds(behavior["calls"])[-1] == "remove"


def test_installer_fails_cleanly_when_leftover_removal_fails(installer) -> None:
    """A failing removal of a stopped leftover exits with 1, no boot."""
    behavior, config, _store = installer
    behavior["installer_entry"] = {"name": "circus-skills", "status": "Stopped"}
    behavior["remove_fails"] = True
    with pytest.raises(InstallerError) as excinfo:
        run_skills_installer(
            cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
        )
    assert excinfo.value.exit_code == 1
    assert "run" not in _kinds(behavior["calls"])
    assert "cannot remove the leftover installer sandbox" in str(excinfo.value)


class _FakeStream:
    """Stream fake with a configurable ``isatty`` and a binary buffer."""

    def __init__(self, tty: bool) -> None:
        self._tty = tty
        self.buffer = io.BytesIO()

    def isatty(self) -> bool:
        return self._tty


@pytest.mark.parametrize(
    ("stdin", "stdout", "expected"),
    [
        (_FakeStream(True), _FakeStream(True), "attach"),
        (_FakeStream(False), _FakeStream(True), "exec_piped"),
        (_FakeStream(True), _FakeStream(False), "exec_piped"),
    ],
)
def test_installer_attaches_only_on_a_terminal(
    installer, monkeypatch: pytest.MonkeyPatch, stdin, stdout, expected
) -> None:
    """The skills run attaches only when both streams are terminals.

    Without a host terminal the run goes through a piped gateway
    session, because attach would hang without a TTY.
    """
    behavior, config, _store = installer
    monkeypatch.setattr(skills_installer.sys, "stdin", stdin)
    monkeypatch.setattr(skills_installer.sys, "stdout", stdout)
    run_skills_installer(cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["list"])
    assert behavior["exec_modes"] == [expected]


def test_installer_fails_when_lock_is_held_elsewhere(installer) -> None:
    """A lock held by another process fails the run before any msb call."""
    import os

    behavior, config, _store = installer
    lock_path = (
        Path(os.environ["XDG_STATE_HOME"]) / "agent-circus/skills-installer.lock"
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(InstallerError) as excinfo:
            run_skills_installer(
                cast(MsbInvoker, FakeInvoker(Path("/fake"))),
                config,
                ["add", "owner/repo"],
            )
    assert excinfo.value.exit_code == 1
    assert "another agent-circus skills command" in str(excinfo.value)
    # The lock is taken after the image check: no list/boot/exec happens.
    assert not [c for c in behavior["calls"] if c[0] in ("list", "run", "remove")]


def test_installer_releases_the_lock_after_a_successful_run(installer) -> None:
    """A second run succeeds right after a first one (lock is free)."""
    _behavior, config, _store = installer
    first = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["list"]
    )
    second = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["list"]
    )
    assert (first, second) == (0, 0)


def test_installer_releases_the_lock_after_a_failing_run(installer) -> None:
    """A failed skills CLI run still releases the lock."""
    behavior, config, _store = installer
    behavior["exec_rc"] = 3
    first = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["list"]
    )
    behavior["exec_rc"] = 0
    second = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["list"]
    )
    assert (first, second) == (3, 0)


def test_installer_sdk_backend_boots_and_removes_through_the_gateway(
    installer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole installer lifecycle, including the skills run, goes
    through the gateway.

    Under pytest no host terminal exists, so the skills run takes the
    piped session.
    """
    from fake_gateway import FakeGateway

    import agent_circus.skills_installer as skills_module

    _behavior, config, store = installer
    gateway = FakeGateway()
    captured_binaries: list[str | None] = []

    def fake_create_gateway(binary: str | None = None) -> FakeGateway:
        captured_binaries.append(binary)
        return gateway

    monkeypatch.setattr(skills_module, "create_gateway", fake_create_gateway)

    rc = run_skills_installer(
        cast(MsbInvoker, FakeInvoker(Path("/fake"))), config, ["add", "owner/repo"]
    )

    assert rc == 0
    # The gateway is pinned to the invoker's binary, so the SDK runtime
    # and the gateway share one runtime home.
    assert captured_binaries == ["/fake"]
    boot = gateway.boot_calls[0]
    assert boot["name"] == "circus-skills"
    assert boot["image"] == "localhost/agent-circus-base:abababababab"
    assert boot["memory_mib"] == 4096
    assert boot["env"] == {"DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"}
    assert boot["workdir"] == "/root"
    assert boot["mounts"] == [(str(store / ".agents"), "/root/.agents", False)]
    # The skills CLI itself runs through the gateway (no terminal under
    # pytest, so a piped session in the boot workdir).
    assert gateway.exec_piped_calls[0]["name"] == "circus-skills"
    assert gateway.exec_piped_calls[0]["command"] == [
        "skills",
        "add",
        "-g",
        "owner/repo",
    ]
    assert gateway.exec_piped_calls[0]["workdir"] == "/root"
    assert gateway.remove_calls == ["circus-skills"]
