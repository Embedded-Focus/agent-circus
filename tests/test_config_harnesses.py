"""Tests for the [harnesses] config table."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_circus.config import (
    DEFAULT_HARNESSES,
    HarnessInstallerConfig,
    parse_config,
    read_config_layers,
)
from agent_circus.exceptions import ConfigurationError


def test_parse_harnesses_defaults_to_all_builtins() -> None:
    config = parse_config({})
    assert config.harnesses.enabled == DEFAULT_HARNESSES
    assert config.harnesses.enabled == (
        "claude-code",
        "codex",
        "mistral-vibe",
        "opencode",
        "pi",
    )
    assert config.harnesses.pins == {}
    assert config.harnesses.installer == HarnessInstallerConfig()


def test_parse_harnesses_defaults_exclude_hermes() -> None:
    config = parse_config({})
    assert "hermes" not in config.harnesses.enabled


def test_parse_harnesses_reads_enabled_pins_and_installer() -> None:
    config = parse_config(
        {
            "harnesses": {
                "enabled": ["pi", "codex"],
                "installer": {"memory": "2G", "cpus": 1, "root_disk": "8G"},
                "pi": {"versions": {"pi": "1.9.0", "pi-acp": "latest"}},
                "claude-code": {"versions": {}},
            }
        }
    )
    assert config.harnesses.enabled == ("pi", "codex")
    assert config.harnesses.pins == {
        "pi": {"pi": "1.9.0", "pi-acp": "latest"},
        "claude-code": {},
    }
    assert config.harnesses.installer.memory == "2G"
    assert config.harnesses.installer.cpus == 1
    assert config.harnesses.installer.root_disk == "8G"


def test_parse_harnesses_accepts_empty_enabled_list() -> None:
    config = parse_config({"harnesses": {"enabled": []}})
    assert config.harnesses.enabled == ()


def test_parse_harnesses_accepts_version_with_dots_and_rc() -> None:
    config = parse_config({"harnesses": {"pi": {"versions": {"pi": "1.0.0-rc.1"}}}})
    assert config.harnesses.pins == {"pi": {"pi": "1.0.0-rc.1"}}


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("nope", "harnesses must be a table"),
        ({"enabled": "pi"}, r"harnesses\.enabled must be a list"),
        ({"enabled": ["pi", 3]}, r"harnesses\.enabled must be a list"),
        ({"enabled": ["Bad_Name"]}, "not a valid harness name"),
        ({"enabled": ["installer"]}, "reserved"),
        ({"enabled": ["pi", "pi"]}, r"lists 'pi' twice"),
        ({"installer": {"nope": 1}}, "unknown key"),
        ({"installer": {"cpus": 0}}, r"installer\.cpus must be a positive integer"),
        ({"installer": {"cpus": True}}, r"installer\.cpus must be a positive integer"),
        ({"installer": {"cpus": "2"}}, r"installer\.cpus must be a positive integer"),
        (
            {"installer": {"memory": ""}},
            r"installer\.memory must be a non-empty string",
        ),
        ({"installer": "nope"}, r"installer must be a table"),
        ({"Bad_Name": {}}, r"harnesses\.Bad_Name is not a valid harness name"),
        ({"pi": "nope"}, r"harnesses\.pi must be a table"),
        ({"pi": {"other": {}}}, "unknown key"),
        ({"pi": {"versions": "nope"}}, r"versions must be a table"),
        ({"pi": {"versions": {"Bad_Key": "1"}}}, "not a valid version key"),
        ({"pi": {"versions": {"bad key": "1"}}}, "not a valid version key"),
        ({"pi": {"versions": {"pi": "bad value!"}}}, "must be a version"),
        ({"pi": {"versions": {"pi": ""}}}, "must be a version"),
        ({"pi": {"versions": {"pi": 1}}}, "must be a version"),
    ],
)
def test_parse_harnesses_rejects_invalid_values(raw: Any, match: str) -> None:
    with pytest.raises(ConfigurationError, match=match):
        parse_config({"harnesses": raw})


def test_parse_harnesses_reads_settings() -> None:
    config = parse_config(
        {
            "harnesses": {
                "enabled": ["pi", "codex"],
                "pi": {"settings": {"model": "my-model"}},
                "codex": {"versions": {"codex": "1.0.0"}},
            }
        }
    )
    assert config.harnesses.settings["pi"] == {"model": "my-model"}
    assert config.harnesses.pins["pi"] == {}
    assert config.harnesses.settings["codex"] == {}
    assert config.harnesses.pins["codex"] == {"codex": "1.0.0"}


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ({"pi": {"settings": "nope"}}, r"harnesses\.pi\.settings must be a table"),
        (
            {"pi": {"settings": {"model": 1}}},
            r"harnesses\.pi\.settings\.model must be a string",
        ),
        (
            {"pi": {"settings": {"model": ["a"]}}},
            r"harnesses\.pi\.settings\.model must be a string",
        ),
    ],
)
def test_parse_harnesses_rejects_invalid_settings(raw: Any, match: str) -> None:
    with pytest.raises(ConfigurationError, match=match):
        parse_config({"harnesses": raw})


def test_user_and_project_harness_settings_merge_key_by_key(tmp_path: Path) -> None:
    user_dir = tmp_path / "userconfig"
    (user_dir / "agent-circus").mkdir(parents=True)
    (user_dir / "agent-circus" / "config.toml").write_bytes(
        b"[harnesses.hermes.settings]\n"
        b'model = "user-model"\n'
        b'public_url = "https://user.example"\n'
    )
    project_dir = tmp_path / "project"
    (project_dir / ".agent-circus").mkdir(parents=True)
    (project_dir / ".agent-circus" / "config.toml").write_bytes(
        b"[harnesses.hermes.settings]\n"
        b'model = "project-model"\n'
        b'webapp_password = "file-value"\n'
    )
    environ = {"XDG_CONFIG_HOME": str(user_dir)}
    config = parse_config(read_config_layers(project_dir, environ))
    assert config.harnesses.settings["hermes"] == {
        "model": "project-model",
        "public_url": "https://user.example",
        "webapp_password": "file-value",
    }


def test_user_and_project_harness_pins_merge(tmp_path: Path) -> None:
    user_dir = tmp_path / "userconfig"
    (user_dir / "agent-circus").mkdir(parents=True)
    (user_dir / "agent-circus" / "config.toml").write_bytes(
        b'[harnesses]\nenabled = ["pi"]\n[harnesses.pi.versions]\npi = "1.8.0"\n'
    )
    project_dir = tmp_path / "project"
    (project_dir / ".agent-circus").mkdir(parents=True)
    (project_dir / ".agent-circus" / "config.toml").write_bytes(
        b'[harnesses]\nenabled = ["pi", "codex"]\n'
        b"[harnesses.pi.versions]\n"
        b'pi-acp = "0.0.35"\n'
        b"[harnesses.codex.versions]\n"
        b'codex = "0.174.0"\n'
    )
    environ = {"XDG_CONFIG_HOME": str(user_dir)}
    config = parse_config(read_config_layers(project_dir, environ))
    # The project enabled list replaces the user list; the version pins
    # of both layers are kept per harness and per key.
    assert config.harnesses.enabled == ("pi", "codex")
    assert config.harnesses.pins["pi"] == {"pi": "1.8.0", "pi-acp": "0.0.35"}
    assert config.harnesses.pins["codex"] == {"codex": "0.174.0"}
