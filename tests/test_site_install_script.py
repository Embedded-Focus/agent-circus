"""Tests for the public install script ``site/install.sh``."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "site" / "install.sh"
DEVELOP_PACKAGE = (
    "agent-circus @ https://github.com/Embedded-Focus/agent-circus"
    "/archive/refs/heads/develop.tar.gz"
)

# Records the arguments of "uv tool install", one per line.
UV_STUB = """#!/bin/sh
if [ "$2" = install ]; then printf '%s\\n' "$@" >"$UV_STUB_LOG"; fi
"""


def run_script(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess, Path]:
    """Run the script through a pipe with a stub ``uv``, as a user does.

    :param tmp_path: Folder for the stub and its log.
    :param args: Options for the script.
    :returns: The finished process and the path of the stub log.
    """
    log = tmp_path / "uv.log"
    uv = tmp_path / "uv"
    uv.write_text(UV_STUB)
    uv.chmod(0o755)
    result = subprocess.run(
        ["sh", "-s", "--", *args],
        input=SCRIPT.read_text(),
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "UV_STUB_LOG": str(log),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, log


@pytest.mark.parametrize(
    ("args", "package"),
    [((), "agent-circus"), (("--develop",), DEVELOP_PACKAGE)],
)
def test_install_selects_package_source(
    tmp_path: Path, args: tuple[str, ...], package: str
) -> None:
    result, log = run_script(tmp_path, *args)

    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "tool",
        "install",
        "--upgrade",
        "--reinstall-package",
        "agent-circus",
        package,
    ]


def test_install_rejects_unknown_option(tmp_path: Path) -> None:
    result, log = run_script(tmp_path, "--develp")

    assert result.returncode == 1
    assert "Unknown option: --develp" in result.stderr
    assert not log.exists()
