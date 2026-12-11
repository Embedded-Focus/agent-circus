"""Tests for loading a harness definition from harness.toml."""

from __future__ import annotations

from pathlib import Path

import pytest
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

from agent_circus.exceptions import ConfigurationError, HarnessError
from agent_circus.harness import (
    HARNESS_FILE_NAME,
    HarnessSource,
    HostMapping,
    load_harness_definition,
)
from agent_circus.oci.state import parse_image_api as _parse_image_api

FULL_TOML = """\
name = "sample"
description = "Sample harness with every table"
image_api = "1.2"

[install]
file = "install.sh"

[versions]
sample = "1.2.3"
sample-acp = "0.1.0"

[commands]
sample = "node_modules/.bin/sample"
sample-acp = "node_modules/.bin/sample-acp"

[env]
SAMPLE_OPTION = "on"

[[config_mounts]]
host = "~/.sample"
guest = "/root/.sample"

[[config_copies]]
host = "~/.sample.json"
guest = "/root/.sample.json"

[[skill_mounts]]
host = "~/.sample/skills"
guest = "/root/.sample/skills"

[check]
command = ["sample", "--version"]

[hooks.startup]
file = "startup.sh"
"""


def test_load_harness_definition_reads_full_example(tmp_path: Path) -> None:
    folder = write_definition(
        tmp_path,
        "sample",
        FULL_TOML,
        files={"startup.sh": "#!/bin/sh\n", "notes.txt": "hello"},
    )
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    assert definition.name == "sample"
    assert definition.description == "Sample harness with every table"
    assert definition.path == folder
    assert definition.source == HarnessSource.PROJECT
    assert definition.image_api == _parse_image_api("1.2")
    assert definition.install_file == "install.sh"
    assert definition.versions == {"sample": "1.2.3", "sample-acp": "0.1.0"}
    assert definition.commands == {
        "sample": "node_modules/.bin/sample",
        "sample-acp": "node_modules/.bin/sample-acp",
    }
    assert definition.env == {"SAMPLE_OPTION": "on"}
    assert [(m.host, m.guest) for m in definition.config_mounts] == [
        ("~/.sample", "/root/.sample")
    ]
    assert [(m.host, m.guest) for m in definition.config_copies] == [
        ("~/.sample.json", "/root/.sample.json")
    ]
    assert [(m.host, m.guest) for m in definition.skill_mounts] == [
        ("~/.sample/skills", "/root/.sample/skills")
    ]
    assert definition.check_command == ("sample", "--version")
    assert definition.startup_hook is not None
    assert definition.startup_hook.file == "startup.sh"
    assert definition.prefix == "/opt/harnesses/sample"


def test_host_mapping_host_path_resolves_below_home(tmp_path: Path) -> None:
    mapping = HostMapping(host="~/.sample", guest="/root/.sample")
    assert mapping.below_home == ".sample"
    assert mapping.host_path(tmp_path) == tmp_path / ".sample"


def test_load_harness_definition_applies_defaults_for_optional_tables(
    tmp_path: Path,
) -> None:
    folder = write_definition(tmp_path, "sample")
    definition = load_harness_definition(folder, HarnessSource.BUILT_IN)
    assert definition.versions == {}
    assert definition.commands == {}
    assert definition.env == {}
    assert definition.config_mounts == ()
    assert definition.config_copies == ()
    assert definition.skill_mounts == ()
    assert definition.check_command is None
    assert definition.startup_hook is None
    assert definition.source == HarnessSource.BUILT_IN


@pytest.mark.parametrize(
    ("toml_text", "match"),
    [
        (
            MINIMAL_HARNESS_TOML.format(name="sample").replace(
                'image_api = "1"', 'image_api = "1"\nextra = "x"'
            ),
            "unknown key",
        ),
        (
            'name = "sample"\ndescription = "d"\nimage_api = "1"\n',
            "missing key",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="other"),
            "must equal the folder name",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample").replace(
                'description = "Test harness"', 'description = ""'
            ),
            "description",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample").replace(
                'image_api = "1"', 'image_api = "1.2.3"'
            ),
            "image_api",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample").replace(
                'file = "install.sh"', 'file = "sub/install.sh"'
            ),
            "plain file name",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample").replace(
                'file = "install.sh"', 'file = "nope.sh"'
            ),
            "missing file",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + '[versions]\nBAD = "1"\n',
            "not a valid version key",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[versions]\nsample = "bad!"\n',
            "must be a version",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[commands]\nsample = "/bin/sample"\n',
            "relative",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[commands]\nsample = "../x"\n',
            "below the prefix",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + '[commands]\n"-bad" = "x"\n',
            "command",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + '[env]\n1BAD = "x"\n',
            "not a valid environment variable",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[[config_mounts]]\nhost = ".claude"\nguest = "/root/.claude"\n',
            "start with",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[[config_mounts]]\nhost = "~/../x"\nguest = "/root/x"\n',
            r"\.\.",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[[config_mounts]]\nhost = "~/.claude"\nguest = "root/.claude"\n',
            "absolute",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + "[[skill_mounts]]\nhost = '~/.agents/skills'\n"
            "guest = '/root/.agents/skills'\n",
            "/root/.agents",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[[config_mounts]]\nhost = "~/.a"\nguest = "/root/.a"\n'
            '[[config_copies]]\nhost = "~/.b"\nguest = "/root/.a"\n',
            "twice",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + "[check]\ncommand = []\n",
            "non-empty",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + '[check]\ncommand = [""]\n',
            "non-empty",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + "[check]\nnope = 1\n",
            "check",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample") + '[hooks]\nnope = "x"\n',
            "hooks",
        ),
        (
            MINIMAL_HARNESS_TOML.format(name="sample")
            + '[hooks.startup]\nfile = "nope.sh"\n',
            "missing file",
        ),
    ],
)
def test_load_harness_definition_rejects_invalid_definitions(
    tmp_path: Path, toml_text: str, match: str
) -> None:
    folder = write_definition(tmp_path, "sample", toml_text)
    with pytest.raises(HarnessError, match=match):
        load_harness_definition(folder, HarnessSource.PROJECT)


def test_load_harness_definition_rejects_bad_folder_name(tmp_path: Path) -> None:
    folder = write_definition(tmp_path, "sample")
    broken = tmp_path / "Bad_Name"
    folder.rename(broken)
    with pytest.raises(HarnessError, match="not a valid harness name"):
        load_harness_definition(broken, HarnessSource.PROJECT)


def test_load_harness_definition_rejects_reserved_folder_name(tmp_path: Path) -> None:
    folder = write_definition(tmp_path, "installer")
    with pytest.raises(HarnessError, match="reserved"):
        load_harness_definition(folder, HarnessSource.PROJECT)


def test_load_harness_definition_rejects_symlink_in_folder(tmp_path: Path) -> None:
    folder = write_definition(tmp_path, "sample")
    (folder / "link.sh").symlink_to(folder / "install.sh")
    with pytest.raises(HarnessError, match="symbolic link"):
        load_harness_definition(folder, HarnessSource.PROJECT)


def test_load_harness_definition_rejects_missing_harness_toml(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "install.sh").write_text("#!/bin/sh\n")
    with pytest.raises(HarnessError, match=HARNESS_FILE_NAME):
        load_harness_definition(folder, HarnessSource.PROJECT)


def test_load_harness_definition_rejects_invalid_toml(tmp_path: Path) -> None:
    folder = write_definition(tmp_path, "sample", "name = ")
    with pytest.raises(HarnessError, match="not valid TOML"):
        load_harness_definition(folder, HarnessSource.PROJECT)


def test_load_harness_definition_rejects_inline_startup_script(
    tmp_path: Path,
) -> None:
    folder = write_definition(
        tmp_path,
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample") + '[hooks]\nstartup = "echo hi"\n',
    )
    with pytest.raises(HarnessError, match="must be a table"):
        load_harness_definition(folder, HarnessSource.PROJECT)


def test_supports_image_api_requires_same_major_and_minimum(tmp_path: Path) -> None:
    folder = write_definition(
        tmp_path,
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample").replace(
            'image_api = "1"', 'image_api = "1.2"'
        ),
    )
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    assert definition.supports_image_api(_parse_image_api("1.2.0"))
    assert definition.supports_image_api(_parse_image_api("1.2.3"))
    assert not definition.supports_image_api(_parse_image_api("1.1"))
    assert not definition.supports_image_api(_parse_image_api("2.0"))


def test_harness_error_is_configuration_error() -> None:
    assert issubclass(HarnessError, ConfigurationError)
