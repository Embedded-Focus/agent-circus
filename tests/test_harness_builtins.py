"""Tests for the built-in harness definitions."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
from harness_helpers import builtin_selection

from agent_circus.config import DEFAULT_HARNESSES
from agent_circus.harness import (
    BUILTIN_HARNESS_DIR,
    HarnessSource,
    HostMapping,
    load_harness_definition,
)

#: npm package of every ``[versions]`` key, per npm-based built-in harness.
BUILTIN_PACKAGES: dict[str, dict[str, str]] = {
    "claude-code": {
        "claude-code": "@anthropic-ai/claude-code",
        "claude-agent-acp": "@agentclientprotocol/claude-agent-acp",
    },
    "codex": {
        "codex": "@openai/codex",
        "codex-acp": "@agentclientprotocol/codex-acp",
    },
    "opencode": {"opencode": "@opencode/cli"},
    "pi": {
        "pi": "@earendil-works/pi-coding-agent",
        "pi-acp": "pi-acp",
    },
}

#: The one built-in harness that installs from PyPI with uv instead of
#: npm; it ships ``pyproject.toml`` and ``uv.lock`` instead of npm files.
UV_HARNESS = "mistral-vibe"
UV_PACKAGE = "mistral-vibe"

BUILTIN_NAMES = sorted(
    entry.name
    for entry in BUILTIN_HARNESS_DIR.iterdir()
    if entry.is_dir() and (entry / "harness.toml").is_file()
)

OPT_IN_HARNESSES: frozenset[str] = frozenset()

NPM_HARNESSES = sorted(set(DEFAULT_HARNESSES) - {UV_HARNESS})


def _load(name: str):
    return load_harness_definition(BUILTIN_HARNESS_DIR / name, HarnessSource.BUILT_IN)


def test_builtin_harness_names_cover_defaults_and_opt_ins() -> None:
    assert set(BUILTIN_NAMES) == set(DEFAULT_HARNESSES) | OPT_IN_HARNESSES
    assert set(DEFAULT_HARNESSES).isdisjoint(OPT_IN_HARNESSES)


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_builtin_definitions_load(name: str) -> None:
    definition = _load(name)
    assert definition.name == name
    assert definition.source == HarnessSource.BUILT_IN
    assert definition.image_api.major == 1
    assert definition.install_file == "install.sh"


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_versions_match_package_json(name: str) -> None:
    definition = _load(name)
    with (BUILTIN_HARNESS_DIR / name / "package.json").open() as stream:
        dependencies = json.load(stream)["dependencies"]
    assert definition.versions.keys() == BUILTIN_PACKAGES[name].keys()
    for key, package in BUILTIN_PACKAGES[name].items():
        assert dependencies[package] == definition.versions[key]
    assert set(dependencies) == set(BUILTIN_PACKAGES[name].values())


def test_builtin_versions_match_pyproject() -> None:
    definition = _load(UV_HARNESS)
    with (BUILTIN_HARNESS_DIR / UV_HARNESS / "pyproject.toml").open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]
    assert definition.versions.keys() == {UV_HARNESS}
    assert dependencies == [f"{UV_PACKAGE}=={definition.versions[UV_HARNESS]}"]


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_lockfile_matches_package_json(name: str) -> None:
    with (BUILTIN_HARNESS_DIR / name / "package.json").open() as stream:
        dependencies = json.load(stream)["dependencies"]
    with (BUILTIN_HARNESS_DIR / name / "package-lock.json").open() as stream:
        packages = json.load(stream)["packages"]
    assert packages[""]["dependencies"] == dependencies
    for package, version in dependencies.items():
        assert packages[f"node_modules/{package}"]["version"] == version


def test_builtin_uv_lockfile_matches_pyproject() -> None:
    with (BUILTIN_HARNESS_DIR / UV_HARNESS / "pyproject.toml").open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]
    with (BUILTIN_HARNESS_DIR / UV_HARNESS / "uv.lock").open("rb") as stream:
        lock = tomllib.load(stream)
    packages = {package["name"]: package for package in lock["package"]}
    root = packages[f"agent-circus-harness-{UV_HARNESS}"]
    assert root["metadata"]["requires-dist"] == [
        {"name": UV_PACKAGE, "specifier": f"=={dependencies[0].split('==')[1]}"}
    ]
    assert packages[UV_PACKAGE]["version"] == dependencies[0].split("==")[1]


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_commands_exist_in_lockfile(name: str) -> None:
    definition = _load(name)
    with (BUILTIN_HARNESS_DIR / name / "package-lock.json").open() as stream:
        packages = json.load(stream)["packages"]
    assert definition.commands.keys()
    for link, target in definition.commands.items():
        assert target == f"node_modules/.bin/{link}"
        owners = [
            entry
            for entry, value in packages.items()
            if entry.startswith("node_modules/")
            and entry.count("node_modules/") == 1
            and link in (value.get("bin") or {})
        ]
        assert owners, f"no package in the lockfile provides the command {link!r}"


def test_builtin_commands_live_in_the_venv() -> None:
    definition = _load(UV_HARNESS)
    assert definition.commands.keys()
    for target in definition.commands.values():
        parts = target.split("/")
        assert parts[:2] == [".venv", "bin"], (
            f"the command target {target!r} does not point into the venv"
        )


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_builtin_install_scripts_pass_sh_syntax_check(name: str) -> None:
    script = BUILTIN_HARNESS_DIR / name / "install.sh"
    subprocess.run(["sh", "-n", str(script)], check=True)


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_builtin_install_scripts_use_every_version_variable(name: str) -> None:
    definition = _load(name)
    script = (BUILTIN_HARNESS_DIR / name / "install.sh").read_text()
    for key in definition.versions:
        variable = f"$HARNESS_VERSION_{key.upper().replace('-', '_')}"
        assert variable in script, f"install.sh does not use {variable}"


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_install_scripts_record_npm_packages(name: str) -> None:
    script = (BUILTIN_HARNESS_DIR / name / "install.sh").read_text()
    for key, package in BUILTIN_PACKAGES[name].items():
        pair = f"{key}={package}"
        assert pair in script, f"the versions.json block does not name {pair}"


def test_builtin_install_script_records_pypi_package() -> None:
    script = (BUILTIN_HARNESS_DIR / UV_HARNESS / "install.sh").read_text()
    assert f'"{UV_PACKAGE}": ' in script, (
        "the versions.json block does not name the PyPI package"
    )


def test_builtin_npmrc_allows_only_expected_scripts() -> None:
    expected = {
        "claude-code": "allow-scripts=@anthropic-ai/claude-code\n",
        "opencode": "allow-scripts=@opencode/cli\n",
    }
    for name, content in expected.items():
        npmrc = BUILTIN_HARNESS_DIR / name / ".npmrc"
        assert npmrc.read_text() == content
    for name in ("codex", "mistral-vibe", "pi"):
        assert not (BUILTIN_HARNESS_DIR / name / ".npmrc").exists()


def test_builtin_selection_matches_2x_tables(tmp_path: Path) -> None:
    selection = builtin_selection(tmp_path)
    assert selection.names == DEFAULT_HARNESSES
    assert selection.command_owners() == {
        "claude": "claude-code",
        "claude-agent-acp": "claude-code",
        "codex": "codex",
        "codex-acp": "codex",
        "vibe": "mistral-vibe",
        "vibe-acp": "mistral-vibe",
        "opencode": "opencode",
        "pi": "pi",
        "pi-acp": "pi",
    }
    assert selection.config_mounts() == [
        ("claude-code", HostMapping("~/.claude", "/root/.claude")),
        ("codex", HostMapping("~/.codex", "/root/.codex")),
        ("mistral-vibe", HostMapping("~/.vibe", "/root/.vibe")),
    ]
    assert selection.config_copies() == [
        ("claude-code", HostMapping("~/.claude.json", "/root/.claude.json")),
        (
            "opencode",
            HostMapping(
                "~/.config/opencode/opencode.json",
                "/root/.config/opencode/opencode.json",
            ),
        ),
        (
            "pi",
            HostMapping("~/.pi/agent/settings.json", "/root/.pi/agent/settings.json"),
        ),
        (
            "pi",
            HostMapping("~/.pi/agent/models.json", "/root/.pi/agent/models.json"),
        ),
    ]
    assert selection.skill_mounts() == [
        (
            "mistral-vibe",
            HostMapping("~/.vibe/skills", "/root/.vibe/skills"),
        ),
        (
            "opencode",
            HostMapping("~/.config/opencode/skills", "/root/.config/opencode/skills"),
        ),
        (
            "opencode",
            HostMapping("~/.config/opencode/skill", "/root/.config/opencode/skill"),
        ),
        ("pi", HostMapping("~/.pi/agent/skills", "/root/.pi/agent/skills")),
    ]
    assert selection.env() == {"NODE_OPTIONS": "--max-old-space-size=4096"}
