"""Tests for the ``agent-circus init`` CLI command."""

import tomllib
from pathlib import Path

from typer.testing import CliRunner

from agent_circus.cli import app

runner = CliRunner()


def test_init_creates_config_and_prints_next_step(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    result = runner.invoke(app, ["init", "--workspace", str(workspace)])
    assert result.exit_code == 0
    config_path = workspace / ".agent-circus" / "config.toml"
    assert config_path.is_file()
    assert f"Created {config_path.resolve()} with project name demo." in result.output
    assert "Edit the file, then run: agent-circus up" in result.output


def test_init_name_option_sets_project_name(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    result = runner.invoke(
        app, ["init", "--workspace", str(workspace), "--name", "other"]
    )
    assert result.exit_code == 0
    content = (workspace / ".agent-circus" / "config.toml").read_text(encoding="utf-8")
    assert 'name = "other"' in content


def test_init_existing_file_fails_without_force(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    (workspace / ".agent-circus").mkdir(parents=True)
    (workspace / ".agent-circus" / "config.toml").write_text(
        "original", encoding="utf-8"
    )
    result = runner.invoke(app, ["init", "--workspace", str(workspace)])
    assert result.exit_code == 1
    assert "Pass --force to replace it." in result.output


def test_init_force_replaces_file(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    (workspace / ".agent-circus").mkdir(parents=True)
    config_path = workspace / ".agent-circus" / "config.toml"
    config_path.write_text("original", encoding="utf-8")
    result = runner.invoke(app, ["init", "--workspace", str(workspace), "--force"])
    assert result.exit_code == 0
    assert 'name = "demo"' in config_path.read_text(encoding="utf-8")


def test_init_invalid_name_fails(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    result = runner.invoke(
        app, ["init", "--workspace", str(workspace), "--name", "Bad Name"]
    )
    assert result.exit_code == 1
    assert result.output.startswith("Error: ")


def test_init_unwritable_config_dir_fails_without_traceback(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    (workspace / ".agent-circus").write_text("not a directory", encoding="utf-8")
    result = runner.invoke(app, ["init", "--workspace", str(workspace)])
    assert result.exit_code == 1
    assert result.output.startswith("Error: Cannot write ")
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_init_shadow_option_writes_deduplicated_list(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    result = runner.invoke(
        app,
        [
            "init",
            "--workspace",
            str(workspace),
            "--shadow",
            ".env",
            "--shadow",
            ".env",
            "--shadow",
            ".env.local",
        ],
    )
    assert result.exit_code == 0
    config_path = workspace / ".agent-circus" / "config.toml"
    content = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    assert parsed["shadow"] == [".env", ".env.local"]


def test_init_shadow_existing_file_guard_still_applies(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    (workspace / ".agent-circus").mkdir(parents=True)
    (workspace / ".agent-circus" / "config.toml").write_text(
        "original", encoding="utf-8"
    )
    result = runner.invoke(
        app, ["init", "--workspace", str(workspace), "--shadow", ".env"]
    )
    assert result.exit_code == 1
    assert "Pass --force to replace it." in result.output


def test_init_invalid_shadow_entry_fails(tmp_path: Path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    result = runner.invoke(
        app, ["init", "--workspace", str(workspace), "--shadow", "../out"]
    )
    assert result.exit_code == 1
    assert "must stay below the project root" in result.output
