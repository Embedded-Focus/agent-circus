"""Helpers to write harness definition folders in tests."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from agent_circus.config import HarnessesConfig
from agent_circus.harness import HARNESS_FILE_NAME, SelectedHarnesses, select_harnesses

MINIMAL_HARNESS_TOML = """\
name = "{name}"
description = "Test harness"
image_api = "1"

[install]
file = "install.sh"
"""


def write_definition(
    root: Path,
    name: str,
    toml_text: str | None = None,
    *,
    files: Mapping[str, str] | None = None,
) -> Path:
    """Write one harness definition folder below ``root``.

    The folder gets a ``harness.toml`` (``MINIMAL_HARNESS_TOML`` with the
    name, or ``toml_text``), an ``install.sh``, and every extra file of
    ``files``.

    :param root: Folder that receives the definition folder.
    :param name: Harness name and folder name.
    :param toml_text: Content of ``harness.toml``, or ``None`` for the
        minimal definition.
    :param files: Extra file name -> content pairs.
    :returns: The definition folder.
    """
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    text = (
        toml_text if toml_text is not None else MINIMAL_HARNESS_TOML.format(name=name)
    )
    (folder / HARNESS_FILE_NAME).write_text(text)
    (folder / "install.sh").write_text("#!/bin/sh\n")
    for file_name, content in (files or {}).items():
        (folder / file_name).write_text(content)
    return folder


def builtin_selection(tmp_path: Path) -> SelectedHarnesses:
    """Select the four built-in harnesses with the default config.

    :param tmp_path: Test folder that stands in for the host; the
        project workspace and the user config folder live below it, so
        no project or user definition can shadow a built-in one.
    :returns: The selection of the built-in definitions.
    """
    return select_harnesses(
        HarnessesConfig(),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )
