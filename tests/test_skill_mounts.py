"""Tests for read-only user skill directory mounts and their drift warning."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from harness_helpers import builtin_selection

from agent_circus.cli import _warn_on_agent_skill_mount_drift
from agent_circus.config import AgentCircusConfig
from agent_circus.exceptions import MsbCommandError
from agent_circus.harness import resolve_agent_skill_mounts
from agent_circus.system_skills import CLAUDE_MANAGED_SKILLS_GUEST_DIR


def test_resolve_agent_skill_mounts_returns_empty_without_dirs(
    tmp_path, caplog
) -> None:
    """Missing skill directories yield no mounts and no warning log."""
    with caplog.at_level(logging.WARNING):
        result = resolve_agent_skill_mounts(
            builtin_selection(tmp_path), environ={"HOME": str(tmp_path)}
        )
    assert result == []
    assert caplog.text == ""


def test_resolve_agent_skill_mounts_mounts_existing_dirs_read_only(
    tmp_path,
) -> None:
    """Existing skill directories are mounted read-only in declaration order."""
    home = tmp_path
    (home / ".pi" / "agent" / "skills").mkdir(parents=True)
    (home / ".config" / "opencode" / "skills").mkdir(parents=True)
    result = resolve_agent_skill_mounts(
        builtin_selection(tmp_path), environ={"HOME": str(home)}
    )
    # Name order over the selected harnesses (plan decision 8).
    assert result == [
        (str(home / ".config/opencode/skills"), "/root/.config/opencode/skills:ro"),
        (str(home / ".pi/agent/skills"), "/root/.pi/agent/skills:ro"),
    ]


def test_resolve_agent_skill_mounts_ignores_host_agents_skills(
    tmp_path,
) -> None:
    """Host ``~/.agents/skills`` is not mounted; the system store owns it."""
    home = tmp_path
    (home / ".agents" / "skills").mkdir(parents=True)
    result = resolve_agent_skill_mounts(
        builtin_selection(tmp_path), environ={"HOME": str(home)}
    )
    assert result == []


def test_resolve_agent_skill_mounts_skips_missing_dir(tmp_path) -> None:
    """Only the existing skill directory is mounted."""
    home = tmp_path
    (home / ".pi" / "agent" / "skills").mkdir(parents=True)
    result = resolve_agent_skill_mounts(
        builtin_selection(tmp_path), environ={"HOME": str(home)}
    )
    assert result == [(str(home / ".pi/agent/skills"), "/root/.pi/agent/skills:ro")]


def test_resolve_agent_skill_mounts_ignores_file_in_place_of_dir(
    tmp_path,
) -> None:
    """A regular file at the skills path is not mounted."""
    home = tmp_path
    (home / ".pi" / "agent").mkdir(parents=True)
    (home / ".pi" / "agent" / "skills").write_text("not a directory")
    result = resolve_agent_skill_mounts(
        builtin_selection(tmp_path), environ={"HOME": str(home)}
    )
    assert result == []


class InspectInvoker:
    """Invoker double: records argv and answers every call with inspect JSON."""

    def __init__(self, binds: list[dict] | None = None, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.binds = binds or []
        self.fail = fail

    def run(self, args: list[str], check: bool = True) -> SimpleNamespace:
        self.calls.append(args)
        if self.fail:
            raise MsbCommandError("inspect failed", returncode=1, stderr="")
        stdout = json.dumps({"config": {"mounts": self.binds}})
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)


@pytest.fixture
def skills_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a system skill store and point ``XDG_DATA_HOME`` at its root.

    :param tmp_path: Per-test temporary directory.
    :param monkeypatch: Pytest environment patch helper.
    :returns: The store root directory.
    """
    store = tmp_path / "xdg-data" / "agent-circus" / "system-skills"
    (store / ".agents" / "skills").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return store


def invoker_document(binds=None, *, fail: bool = False):
    """Return the saved-config document an InspectInvoker would serve."""
    import json as _json

    mounts = binds if binds is not None else []
    if fail:
        return "not json"
    return _json.dumps({"config": {"spec": {"mounts": mounts}}})


def test_warn_on_agent_skill_mount_drift_warns_when_store_mount_missing(
    tmp_path, skills_store, caplog
) -> None:
    """A system store without a sandbox mount triggers a warning."""
    with caplog.at_level(logging.WARNING):
        _warn_on_agent_skill_mount_drift(
            AgentCircusConfig(),
            "agents-demo",
            builtin_selection(tmp_path),
            invoker_document(),
        )
    assert (
        "User or system skill directory mounts (/root/.agents/skills, "
        f"{CLAUDE_MANAGED_SKILLS_GUEST_DIR})" in caplog.text
    )


@pytest.mark.parametrize("guest", ["/root/.agents/skills", "/root/.agents/skills:ro"])
def test_warn_on_agent_skill_mount_drift_passes_when_store_mounted(
    tmp_path, skills_store, caplog, guest
) -> None:
    """Both mounted system store paths pass, with or without ``:ro``."""
    binds = [
        {"type": "Bind", "host": str(skills_store / ".agents/skills"), "guest": guest},
        {
            "type": "Bind",
            "host": str(skills_store / ".agents/skills"),
            "guest": CLAUDE_MANAGED_SKILLS_GUEST_DIR,
        },
    ]
    with caplog.at_level(logging.WARNING):
        _warn_on_agent_skill_mount_drift(
            AgentCircusConfig(),
            "agents-demo",
            builtin_selection(tmp_path),
            invoker_document(binds),
        )
    assert "skill directory mounts" not in caplog.text


def test_warn_on_agent_skill_mount_drift_names_claude_mount_when_missing(
    tmp_path, skills_store, caplog
) -> None:
    """An old sandbox without the Claude mount gets a warning naming it."""
    binds = [
        {
            "type": "Bind",
            "host": str(skills_store / ".agents/skills"),
            "guest": "/root/.agents/skills",
        }
    ]
    with caplog.at_level(logging.WARNING):
        _warn_on_agent_skill_mount_drift(
            AgentCircusConfig(),
            "agents-demo",
            builtin_selection(tmp_path),
            invoker_document(binds),
        )
    assert "User or system skill directory mounts" in caplog.text
    assert CLAUDE_MANAGED_SKILLS_GUEST_DIR in caplog.text


def test_warn_on_agent_skill_mount_drift_skips_inspect_without_mounts(
    tmp_path, monkeypatch, caplog
) -> None:
    """No host skill dirs and no system store: nothing expected, no warning."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    with caplog.at_level(logging.WARNING):
        _warn_on_agent_skill_mount_drift(
            AgentCircusConfig(),
            "agents-demo",
            builtin_selection(tmp_path),
            "{}",
        )
    assert caplog.text == ""


def test_warn_on_agent_skill_mount_drift_ignores_inspect_failure(
    tmp_path, skills_store, caplog
) -> None:
    """A failing inspect skips the check without a warning."""
    with caplog.at_level(logging.WARNING):
        _warn_on_agent_skill_mount_drift(
            AgentCircusConfig(),
            "agents-demo",
            builtin_selection(tmp_path),
            invoker_document(fail=True),
        )
    assert caplog.text == ""


def test_resolve_agent_skill_mounts_mounts_opencode_skill_dirs(tmp_path) -> None:
    """Both opencode config skill directories are mounted read-only."""
    home = tmp_path
    (home / ".config" / "opencode" / "skills").mkdir(parents=True)
    (home / ".config" / "opencode" / "skill").mkdir(parents=True)
    result = resolve_agent_skill_mounts(
        builtin_selection(tmp_path), environ={"HOME": str(home)}
    )
    assert result == [
        (str(home / ".config/opencode/skills"), "/root/.config/opencode/skills:ro"),
        (str(home / ".config/opencode/skill"), "/root/.config/opencode/skill:ro"),
    ]


def test_system_skill_mounts_created_on_demand_and_expected_in_drift(
    tmp_path, monkeypatch
) -> None:
    """``resolve_system_skill_mounts`` creates the store; missing store
    yields none."""
    from agent_circus.system_skills import resolve_system_skill_mounts

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    config = AgentCircusConfig()
    assert resolve_system_skill_mounts(config, create=False) == []
    mounts = resolve_system_skill_mounts(config, create=True)
    store = tmp_path / "xdg-data" / "agent-circus" / "system-skills"
    assert (store / ".agents" / "skills").is_dir()
    assert mounts == [
        (str(store / ".agents/skills"), "/root/.agents/skills:ro"),
        (str(store / ".agents/skills"), CLAUDE_MANAGED_SKILLS_GUEST_DIR + ":ro"),
    ]
    assert resolve_system_skill_mounts(config, create=False) == mounts


def test_system_skill_mounts_warns_and_skips_when_store_cannot_be_created(
    tmp_path, monkeypatch, caplog
) -> None:
    """A store that cannot be created gives no mount and a warning."""
    import agent_circus.system_skills as system_skills_module

    def fail(_store: Path) -> Path:
        raise PermissionError("denied")

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setattr(system_skills_module, "ensure_store", fail)
    with caplog.at_level(logging.WARNING):
        mounts = system_skills_module.resolve_system_skill_mounts(
            AgentCircusConfig(), create=True
        )
    assert mounts == []
    assert "cannot create the system skill store" in caplog.text
