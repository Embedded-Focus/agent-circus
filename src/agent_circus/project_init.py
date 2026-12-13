"""Render and write the starter ``.agent-circus/config.toml`` for a project.

This module holds the logic of the ``agent-circus init`` command. It
contains no CLI code; ``cli.py`` calls :func:`write_project_config` and
formats the output.
"""

from pathlib import Path

from .config import (
    CONFIG_DIR_NAME,
    CONFIG_FILE_NAME,
    parse_shadow_paths,
    sanitize_project_name,
    validate_project_name,
)
from .exceptions import ConfigurationError

PROJECT_NAME_PLACEHOLDER = "__PROJECT_NAME__"
SHADOW_PLACEHOLDER = "__SHADOW__"


def template_path() -> Path:
    """Return the path of the bundled project configuration template.

    The template ships inside the package (``agent_circus/templates/``),
    so this resolves both in source trees and installed wheels.

    :returns: Path to the bundled template.
    """
    return Path(__file__).parent / "templates" / "project-config.toml"


def render_project_config(project_name: str, shadow: tuple[str, ...] = ()) -> str:
    """Render the template with the project name and shadow list filled in.

    :param project_name: Candidate project name for ``[project] name``.
    :param shadow: Shadow entries for the top-level ``shadow`` list.
    :returns: The rendered template content.
    :raises ConfigurationError: If ``validate_project_name`` rejects the
        name.
    """
    name = validate_project_name(project_name)
    template = template_path().read_text(encoding="utf-8")
    # A canonical name is lowercase letters, digits and hyphens, so it
    # needs no TOML quoting.
    rendered = template.replace(PROJECT_NAME_PLACEHOLDER, name)
    if shadow:
        shadow_lines = "shadow = [" + ", ".join(f'"{entry}"' for entry in shadow) + "]"
    else:
        shadow_lines = '# shadow = [".env", ".env.local"]'
    return rendered.replace(SHADOW_PLACEHOLDER, shadow_lines)


def write_project_config(
    workspace: Path,
    project_name: str | None,
    force: bool,
    shadow: list[str] | None = None,
) -> tuple[Path, str]:
    """Write the starter project configuration into a workspace.

    The checks run in a fixed order: legacy 1.x workspace, project
    name, existing file, shadow entries. On any error nothing is
    written and the ``.agent-circus/`` directory is not created.

    :param workspace: Workspace directory that receives the file.
    :param project_name: Explicit project name, or ``None`` to derive
        one from the workspace directory name.
    :param force: Replace an existing project configuration file.
    :param shadow: Workspace-relative files to hide from agents in the
        sandbox (``init --shadow``); validated and deduplicated like the
        top-level ``shadow`` configuration key.
    :returns: Tuple of the written file path and the project name.
    :raises ConfigurationError: If the workspace has 1.x files, the
        project name is missing or invalid, the file exists and
        ``force`` is false, a shadow entry is invalid, or the file
        cannot be written.
    """
    shadow_entries = ()
    config_path = workspace / CONFIG_DIR_NAME / CONFIG_FILE_NAME

    # Order 1: refuse 1.x workspaces even with --force; the files need
    # a migration, not an overwrite.
    if (workspace / CONFIG_DIR_NAME / "compose.yaml").is_file():
        raise ConfigurationError(
            "This workspace has files from agent-circus 1.x "
            "(.agent-circus/compose.yaml). Migrate it first, see MIGRATING.md."
        )

    # Order 2: resolve the project name before touching the filesystem.
    if project_name is not None:
        name = validate_project_name(project_name)
    else:
        # An empty sanitized name fails validation too, so one handler
        # covers both cases.
        try:
            name = validate_project_name(sanitize_project_name(workspace.name))
        except ConfigurationError as e:
            raise ConfigurationError(
                f"Cannot derive a project name from the directory name "
                f"{workspace.name!r}. Pass --name, for example: "
                "agent-circus init --name my-project"
            ) from e

    # Order 3: never overwrite silently.
    if config_path.is_file() and not force:
        raise ConfigurationError(
            f"{config_path.resolve()} already exists. Pass --force to replace it."
        )

    # Order 4: validate the shadow entries before touching the
    # filesystem, so an invalid entry leaves the workspace unchanged.
    shadow_entries = parse_shadow_paths(shadow)

    # Examples: .agent-circus is a regular file, config.toml is a
    # directory, or the workspace is read-only.
    try:
        (workspace / CONFIG_DIR_NAME).mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            render_project_config(name, shadow_entries), encoding="utf-8"
        )
    except OSError as e:
        raise ConfigurationError(f"Cannot write {config_path.resolve()}: {e}") from e
    return config_path, name
