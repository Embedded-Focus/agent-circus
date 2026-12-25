"""Tests for the guest install script and the definition staging."""

from __future__ import annotations

import shlex
import stat
import subprocess
from pathlib import Path

import pytest
from harness_helpers import MINIMAL_HARNESS_TOML, builtin_selection, write_definition

from agent_circus.harness import (
    BUILTIN_HARNESS_DIR,
    HarnessSource,
    load_harness_definition,
)
from agent_circus.harness_installer import (
    GUEST_INPUT_DIR,
    GUEST_PREFIX_ROOT,
    build_install_script,
    describe_exit_code,
    stage_definition,
)


@pytest.fixture
def builtins(tmp_path: Path):
    return builtin_selection(tmp_path)


BUILTIN_NAMES = sorted(
    entry.name
    for entry in BUILTIN_HARNESS_DIR.iterdir()
    if entry.is_dir() and (entry / "harness.toml").is_file()
)


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_install_script_passes_sh_syntax_check(builtins, name: str) -> None:
    selected = builtins.get(name)
    if selected is None:
        definition = load_harness_definition(
            BUILTIN_HARNESS_DIR / name, HarnessSource.BUILT_IN
        )
        from agent_circus.harness import SelectedHarness

        selected = SelectedHarness(
            definition=definition, versions=dict(definition.versions)
        )
    script = build_install_script(selected, "a" * 64, "amd64")
    subprocess.run(["sh", "-n", "-c", script], check=True)


def test_install_script_sets_all_version_variables(builtins) -> None:
    selected = builtins.get("claude-code")
    assert selected is not None
    acp_version = selected.versions["claude-agent-acp"]
    selected = type(selected)(
        definition=selected.definition,
        versions={**selected.versions, "claude-code": "2.2.0"},
    )
    script = build_install_script(selected, "b" * 64, "amd64")
    assert "HARNESS_VERSION_CLAUDE_CODE=2.2.0" in script
    assert f"HARNESS_VERSION_CLAUDE_AGENT_ACP={acp_version}" in script


def test_install_script_quotes_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "agent_circus.harness.BUILTIN_HARNESS_DIR", tmp_path / "builtin"
    )
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[env]\nsample_option = "a value with space and quote\'"\n'
        + '[check]\ncommand = ["sample", "--flag", "a b"]\n'
    )
    write_definition(tmp_path / "builtin", "sample", toml)
    definition = load_harness_definition(
        tmp_path / "builtin" / "sample", HarnessSource.BUILT_IN
    )
    from agent_circus.harness import SelectedHarness

    selected = SelectedHarness(
        definition=definition, versions=dict(definition.versions)
    )
    script = build_install_script(selected, "c" * 64, "amd64")
    check_lines = [
        line
        for line in script.splitlines()
        if line.startswith("env ") and "--flag" in line
    ]
    assert check_lines, script
    line = check_lines[0]
    # Strip the redirect and exit-code suffix before splitting.
    words = shlex.split(line[: line.index('>>"$log"')])
    # env, NAME=value pairs, then the check command words.
    assert words[0] == "env"
    assert words[-3:] == ["sample", "--flag", "a b"]
    env_words = [word for word in words[1:] if word.startswith("sample_option=")]
    assert env_words == ["sample_option=a value with space and quote'"]


def test_install_script_quotes_target_with_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command target with a space is quoted in the test and the ln line."""
    monkeypatch.setattr(
        "agent_circus.harness.BUILTIN_HARNESS_DIR", tmp_path / "builtin"
    )
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[commands]\nsample = "my bin/sample"\n'
    )
    write_definition(tmp_path / "builtin", "sample", toml)
    definition = load_harness_definition(
        tmp_path / "builtin" / "sample", HarnessSource.BUILT_IN
    )
    from agent_circus.harness import SelectedHarness

    selected = SelectedHarness(
        definition=definition, versions=dict(definition.versions)
    )
    script = build_install_script(selected, "a" * 64, "amd64")
    test_line = next(line for line in script.splitlines() if line.startswith("[ -e "))
    ln_line = next(line for line in script.splitlines() if line.startswith("ln -s "))
    # Both lines quote the same full target path.
    assert "'/opt/harnesses/sample/my bin/sample'" in test_line
    assert "'/opt/harnesses/sample/my bin/sample'" in ln_line
    # The test does not splice the raw target into the double-quoted
    # string, so a target with a space cannot split the word.
    assert '"$p/my bin/sample"' not in test_line


def test_install_script_links_each_command(builtins) -> None:
    selected = builtins.get("pi")
    assert selected is not None
    script = build_install_script(selected, "d" * 64, "amd64")
    link_lines = [line for line in script.splitlines() if line.startswith("ln -s ")]
    assert sorted(line.split(" ")[-1] for line in link_lines) == [
        "/usr/local/bin/pi",
        "/usr/local/bin/pi-acp",
    ]
    for line in link_lines:
        target = line.split(" ")[2]
        assert target.startswith(f"{GUEST_PREFIX_ROOT}/pi/")
        assert target.startswith("/")


def test_install_script_checks_clash_before_linking(builtins) -> None:
    selected = builtins.get("pi")
    assert selected is not None
    script = build_install_script(selected, "e" * 64, "amd64")
    clash_positions = [
        position
        for position, line in enumerate(script.splitlines())
        if "exists in the base image" in line
    ]
    link_positions = [
        position
        for position, line in enumerate(script.splitlines())
        if line.startswith("ln -s ")
    ]
    assert clash_positions and link_positions
    assert max(clash_positions) < min(link_positions)


def test_install_script_tars_prefix_and_links_with_fixed_options(builtins) -> None:
    selected = builtins.get("pi")
    assert selected is not None
    script = build_install_script(selected, "f" * 64, "amd64")
    tar_line = next(line for line in script.splitlines() if line.startswith("tar "))
    for option in (
        "--sort=name",
        "--mtime=@0",
        "--owner=0",
        "--group=0",
        "--numeric-owner",
        "-cf",
    ):
        assert option in tar_line, tar_line
    for entry in (
        "opt/harnesses/pi",
        "usr/local/bin/pi",
        "usr/local/bin/pi-acp",
    ):
        assert entry in tar_line
    # No directory entries above the links: the base has them already.
    assert "opt/harnesses usr" not in tar_line
    assert not any(
        token in ("opt/harnesses", "usr", "usr/local", "usr/local/bin")
        for token in shlex.split(tar_line.split("-cf ")[1])
    )


def test_install_script_without_check_has_no_check_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "agent_circus.harness.BUILTIN_HARNESS_DIR", tmp_path / "builtin"
    )
    write_definition(tmp_path / "builtin", "sample")
    definition = load_harness_definition(
        tmp_path / "builtin" / "sample", HarnessSource.BUILT_IN
    )
    from agent_circus.harness import SelectedHarness

    selected = SelectedHarness(
        definition=definition, versions=dict(definition.versions)
    )
    script = build_install_script(selected, "0" * 64, "amd64")
    assert "exit 14" not in script
    assert "$out/" in script


def test_install_script_cleans_up_after_tar(builtins) -> None:
    selected = builtins.get("pi")
    assert selected is not None
    script = build_install_script(selected, "1" * 64, "amd64")
    lines = script.splitlines()
    tar_position = next(
        position for position, line in enumerate(lines) if line.startswith("tar ")
    )
    tail = "\n".join(lines[tar_position + 1 :])
    assert "rm -f /usr/local/bin/pi /usr/local/bin/pi-acp" in tail
    assert 'rm -rf "$p" "$src"' in tail


def test_install_script_mounts_are_fixed_constants() -> None:
    assert GUEST_INPUT_DIR == "/harness-input"
    assert GUEST_PREFIX_ROOT == "/opt/harnesses"


def test_stage_definition_copies_files_and_modes(tmp_path: Path) -> None:
    source = write_definition(
        tmp_path / "root",
        "sample",
        files={"extra.sh": "#!/bin/sh\n"},
    )
    (source / "extra.sh").chmod(0o755)
    staging = tmp_path / "staging"
    staging.mkdir()
    staged = stage_definition(
        load_harness_definition(source, HarnessSource.PROJECT), staging
    )
    assert staged == staging / "sample"
    assert (staged / "harness.toml").is_file()
    mode = (staged / "extra.sh").stat().st_mode
    assert mode & stat.S_IXUSR
    # copytree keeps the file modes of the source.
    assert (staged / "install.sh").stat().st_mode == (
        (source / "install.sh").stat().st_mode
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (10, "install.sh failed"),
        (11, "install.sh did not write .harness/versions.json"),
        (12, "a command target does not exist"),
        (13, "a command link exists in the base image"),
        (14, "the check command failed"),
        (3, "the installer step failed with exit code 3"),
    ],
)
def test_describe_exit_code_names_each_step(code: int, expected: str) -> None:
    assert describe_exit_code(code) == expected
