"""Tests for the harness new scaffold."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_circus.exceptions import HarnessError
from agent_circus.harness import BUILTIN_HARNESS_DIR, HarnessSource
from agent_circus.harness_scaffold import create_harness_definition


def test_new_from_builtin_copies_folder_and_sets_name(tmp_path: Path) -> None:
    target = create_harness_definition(
        "my-pi", tmp_path, from_builtin="pi", source=HarnessSource.USER
    )
    definition_file = target / "harness.toml"
    text = definition_file.read_text()
    assert 'name = "my-pi"' in text
    assert 'name = "pi"' not in text
    # The copy loads and keeps the file modes of install.sh.
    from agent_circus.harness import load_harness_definition

    definition = load_harness_definition(target, HarnessSource.USER)
    assert definition.name == "my-pi"
    assert (target / "install.sh").stat().st_mode == (
        (BUILTIN_HARNESS_DIR / "pi" / "install.sh").stat().st_mode
    )


def test_new_without_from_writes_template_that_loads(tmp_path: Path) -> None:
    target = create_harness_definition("my-tool", tmp_path, source=HarnessSource.USER)
    from agent_circus.harness import load_harness_definition

    definition = load_harness_definition(target, HarnessSource.USER)
    assert definition.name == "my-tool"
    assert (target / "harness.toml").is_file()
    assert (target / "install.sh").is_file()


def test_new_template_install_script_passes_sh_syntax_check(tmp_path: Path) -> None:
    target = create_harness_definition("my-tool", tmp_path, source=HarnessSource.USER)
    subprocess.run(["sh", "-n", str(target / "install.sh")], check=True)


def test_new_refuses_existing_folder(tmp_path: Path) -> None:
    existing = tmp_path / "my-tool"
    existing.mkdir()
    (existing / "marker.txt").write_text("keep me\n")
    with pytest.raises(HarnessError, match="already exists"):
        create_harness_definition("my-tool", tmp_path, source=HarnessSource.USER)
    assert (existing / "marker.txt").is_file()


def test_new_refuses_broken_symlink(tmp_path: Path) -> None:
    (tmp_path / "my-tool").symlink_to(tmp_path / "nowhere")
    with pytest.raises(HarnessError, match="already exists"):
        create_harness_definition("my-tool", tmp_path, source=HarnessSource.USER)


@pytest.mark.parametrize("name", ["Bad", "installer", "enabled", "-nope"])
def test_new_rejects_invalid_and_reserved_names(tmp_path: Path, name: str) -> None:
    with pytest.raises(HarnessError, match=r"not a valid harness name|reserved"):
        create_harness_definition(name, tmp_path, source=HarnessSource.USER)
    assert not (tmp_path / name).exists()


def test_new_rejects_unknown_builtin(tmp_path: Path) -> None:
    with pytest.raises(HarnessError, match="No built-in harness named"):
        create_harness_definition(
            "my-tool", tmp_path, from_builtin="nope", source=HarnessSource.USER
        )
    assert not (tmp_path / "my-tool").exists()


def test_new_removes_copy_when_it_does_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A built-in copy whose name line is gone is removed again."""
    import shutil

    broken_builtin = tmp_path / "builtin" / "pi"
    shutil.copytree(BUILTIN_HARNESS_DIR / "pi", broken_builtin)
    broken = broken_builtin / "harness.toml"
    lines = [
        line
        for line in broken.read_text().splitlines(keepends=True)
        if not line.startswith("name = ")
    ]
    broken.write_text("".join(lines))
    monkeypatch.setattr(
        "agent_circus.harness_scaffold.BUILTIN_HARNESS_DIR", tmp_path / "builtin"
    )

    with pytest.raises(HarnessError):
        create_harness_definition(
            "my-pi", tmp_path, from_builtin="pi", source=HarnessSource.USER
        )
    assert not (tmp_path / "my-pi").exists()
