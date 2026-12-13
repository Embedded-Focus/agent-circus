"""Tests for the ``agent-circus init`` logic in ``project_init``."""

import re
import tomllib

import pytest

from agent_circus.config import parse_config
from agent_circus.exceptions import ConfigurationError
from agent_circus.project_init import (
    PROJECT_NAME_PLACEHOLDER,
    render_project_config,
    write_project_config,
)

SAMPLE_LINE = re.compile(r"^# (\[{1,2}[a-z_.]+\]{1,2}|[A-Za-z_]+ = )")


def test_render_default_template_matches_name_only_config() -> None:
    rendered = render_project_config("demo")
    parsed = parse_config(tomllib.loads(rendered))
    expected = parse_config({"project": {"name": "demo"}})
    assert parsed == expected


def test_render_uncommented_samples_parse() -> None:
    rendered = render_project_config("demo")
    uncommented = "\n".join(
        # Sample lines are commented-out TOML; drop the "# " prefix.
        line[2:] if SAMPLE_LINE.match(line) else line
        for line in rendered.splitlines()
    )
    parsed = parse_config(tomllib.loads(uncommented))
    assert parsed.env_passthrough
    assert parsed.additional_dirs
    assert parsed.daemons
    assert parsed.hooks.provision
    assert parsed.hooks.startup


def test_render_replaces_placeholder() -> None:
    rendered = render_project_config("demo")
    assert 'name = "demo"' in rendered
    assert PROJECT_NAME_PLACEHOLDER not in rendered


def test_render_invalid_name_raises() -> None:
    with pytest.raises(ConfigurationError):
        render_project_config("Bad Name")


def test_write_uses_sanitized_directory_name(tmp_path) -> None:
    workspace = tmp_path / "My_Project"
    workspace.mkdir()
    _, name = write_project_config(workspace, None, force=False)
    assert name == "my-project"
    content = (workspace / ".agent-circus" / "config.toml").read_text(encoding="utf-8")
    assert 'name = "my-project"' in content


def test_write_uses_explicit_name(tmp_path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    _, name = write_project_config(workspace, "other", force=False)
    assert name == "other"


def test_write_existing_file_raises_without_force(tmp_path) -> None:
    workspace = tmp_path / "demo"
    (workspace / ".agent-circus").mkdir(parents=True)
    config_path = workspace / ".agent-circus" / "config.toml"
    config_path.write_text("original", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        write_project_config(workspace, "demo", force=False)
    assert config_path.read_text(encoding="utf-8") == "original"


def test_write_existing_file_replaced_with_force(tmp_path) -> None:
    workspace = tmp_path / "demo"
    (workspace / ".agent-circus").mkdir(parents=True)
    config_path = workspace / ".agent-circus" / "config.toml"
    config_path.write_text("original", encoding="utf-8")
    path, name = write_project_config(workspace, "demo", force=True)
    assert path == config_path
    assert name == "demo"
    assert config_path.read_text(encoding="utf-8") == render_project_config("demo")


def test_write_legacy_project_raises(tmp_path) -> None:
    workspace = tmp_path / "demo"
    (workspace / ".agent-circus").mkdir(parents=True)
    (workspace / ".agent-circus" / "compose.yaml").write_text("", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        write_project_config(workspace, "demo", force=False)
    with pytest.raises(ConfigurationError):
        write_project_config(workspace, "demo", force=True)
    assert not (workspace / ".agent-circus" / "config.toml").exists()


def test_write_unusable_directory_name_raises(tmp_path) -> None:
    workspace = tmp_path / "___"
    workspace.mkdir()
    with pytest.raises(ConfigurationError, match=r"Pass --name, for example"):
        write_project_config(workspace, None, force=False)
    assert not (workspace / ".agent-circus").exists()


def test_render_with_shadow_writes_list_and_no_placeholder() -> None:
    from agent_circus.project_init import SHADOW_PLACEHOLDER

    rendered = render_project_config("demo", shadow=(".env", ".env.local"))
    assert SHADOW_PLACEHOLDER not in rendered
    parsed = tomllib.loads(rendered)
    assert parsed["shadow"] == [".env", ".env.local"]


def test_render_without_shadow_writes_commented_sample() -> None:
    rendered = render_project_config("demo")
    assert '# shadow = [".env", ".env.local"]' in rendered
    assert "shadow" not in tomllib.loads(rendered)


def test_write_with_shadow_deduplicates_entries(tmp_path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    _, name = write_project_config(
        workspace, "demo", force=False, shadow=[".env", ".env", "./.env.local"]
    )
    assert name == "demo"
    content = (workspace / ".agent-circus" / "config.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    assert parsed["shadow"] == [".env", ".env.local"]


def test_write_with_invalid_shadow_leaves_workspace_unchanged(tmp_path) -> None:
    workspace = tmp_path / "demo"
    workspace.mkdir()
    with pytest.raises(ConfigurationError):
        write_project_config(workspace, "demo", force=False, shadow=["../out"])
    assert not (workspace / ".agent-circus").exists()
