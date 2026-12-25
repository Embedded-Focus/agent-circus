"""Tests for loading a harness definition from harness.toml."""

from __future__ import annotations

from pathlib import Path

import pytest
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

from agent_circus.config import ROUTER_GUEST_PORT, DaemonConfig, DataStoreConfig
from agent_circus.exceptions import ConfigurationError, HarnessError
from agent_circus.harness import (
    HARNESS_FILE_NAME,
    HarnessSource,
    HostMapping,
    SettingDefinition,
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


def test_load_harness_definition_reads_settings_in_file_order(tmp_path: Path) -> None:
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """\
[settings.model]
description = "Model name on the server"
required = true

[settings.public_url]
description = "Address that browsers use, for example with Tailscale"

[settings.webapp_password]
description = "Password of the web interface"
host_env = "HERMES_WEBAPP_PASSWORD"
required = true
"""
    )
    folder = write_definition(tmp_path, "sample", toml)
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    assert definition.settings == (
        SettingDefinition(
            name="model",
            description="Model name on the server",
            required=True,
        ),
        SettingDefinition(
            name="public_url",
            description="Address that browsers use, for example with Tailscale",
        ),
        SettingDefinition(
            name="webapp_password",
            description="Password of the web interface",
            required=True,
            host_env="HERMES_WEBAPP_PASSWORD",
        ),
    )


@pytest.mark.parametrize(
    ("settings_toml", "match"),
    [
        ('settings = "nope"\n', "settings must be a table"),
        (
            '[settings.bad-name]\ndescription = "Text"\n',
            (
                "settings.bad-name is not a valid setting name; use lowercase "
                'letters, digits, and "_"'
            ),
        ),
        (
            '[settings]\nmodel = "nope"\n',
            "settings.model must be a table",
        ),
        (
            '[settings.model]\ndescription = "Text"\nextra = "x"\n',
            "settings.model has unknown key(s): extra",
        ),
        ("[settings.model]\n", "settings.model.description must be one line of text"),
        (
            '[settings.model]\ndescription = ""\n',
            "settings.model.description must be one line of text",
        ),
        (
            '[settings.model]\ndescription = "one\\ntwo"\n',
            "settings.model.description must be one line of text",
        ),
        (
            '[settings.model]\ndescription = "a\\rb"\n',
            "settings.model.description must be one line of text",
        ),
        (
            '[settings.model]\ndescription = "Text"\ndefault = 1\n',
            "settings.model.default must be a non-empty string",
        ),
        (
            '[settings.model]\ndescription = "Text"\ndefault = ""\n',
            "settings.model.default must be a non-empty string",
        ),
        (
            '[settings.model]\ndescription = "Text"\nrequired = "yes"\n',
            "settings.model.required must be true or false",
        ),
        (
            '[settings.model]\ndescription = "Text"\nhost_env = "1BAD"\n',
            "settings.model.host_env is not a valid environment variable name",
        ),
        (
            (
                '[settings.model]\ndescription = "Text"\ndefault = "x"\n'
                'host_env = "HOME"\n'
            ),
            "settings.model cannot have both default and host_env",
        ),
        (
            '[settings.model]\ndescription = "Text"\ndefault = "x"\nrequired = true\n',
            "settings.model cannot have both default and required",
        ),
    ],
)
def test_load_harness_definition_reports_setting_errors_with_file(
    tmp_path: Path, settings_toml: str, match: str
) -> None:
    toml = MINIMAL_HARNESS_TOML.format(name="sample")
    if settings_toml.startswith("settings ="):
        toml = toml.replace("[install]", settings_toml + "\n[install]")
    else:
        toml += settings_toml
    folder = write_definition(tmp_path, "sample", toml)
    with pytest.raises(HarnessError) as excinfo:
        load_harness_definition(folder, HarnessSource.PROJECT)
    message = str(excinfo.value)
    assert str(folder / HARNESS_FILE_NAME) in message
    assert match in message


def test_load_harness_definition_reads_daemons(tmp_path: Path) -> None:
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """\
[[daemons]]
name = "sample-web"
command = ["sample", "serve", "--port", "4096"]
autostart = false
port = 4096
workdir = "/workspace"
env = { SAMPLE_MODE = "test" }
env_passthrough = ["re:^SAMPLE_.*$"]
"""
    )
    folder = write_definition(tmp_path, "sample", toml)
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    assert definition.daemons == (
        DaemonConfig(
            name="sample-web",
            command=("sample", "serve", "--port", "4096"),
            autostart=False,
            port=4096,
            workdir="/workspace",
            env={"SAMPLE_MODE": "test"},
            env_passthrough=("re:^SAMPLE_.*$",),
        ),
    )


def test_load_harness_definition_reads_data_stores(tmp_path: Path) -> None:
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """\
[[data_stores]]
name = "hermes-home"
mount_path = "/var/lib/hermes"
size = "10G"

[[data_stores]]
name = "cache"
mount_path = "/var/cache/app"
size = "2G"
"""
    )
    folder = write_definition(tmp_path, "sample", toml)
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    assert definition.data_stores == (
        DataStoreConfig(name="hermes-home", mount_path="/var/lib/hermes", size="10G"),
        DataStoreConfig(name="cache", mount_path="/var/cache/app", size="2G"),
    )


@pytest.mark.parametrize(
    ("stores_toml", "match"),
    [
        (
            '[[data_stores]]\nname = "home"\nmount_path = "/var/lib/home"\n',
            'data_stores[0].size is required, for example "10G"',
        ),
        (
            (
                '[[data_stores]]\nname = "home"\nmount_path = "/var/lib/home"\n'
                'size = "10G"\n'
                '[[data_stores]]\nname = "home"\nmount_path = "/var/lib/two"\n'
                'size = "10G"\n'
            ),
            "data_stores[1].name 'home' is used more than once",
        ),
        (
            (
                '[[data_stores]]\nname = "home"\nmount_path = "/workspace"\n'
                'size = "10G"\n'
            ),
            "data_stores[0].mount_path '/workspace' is reserved",
        ),
    ],
)
def test_load_harness_definition_reports_data_store_errors_with_file(
    tmp_path: Path, stores_toml: str, match: str
) -> None:
    folder = write_definition(
        tmp_path, "sample", MINIMAL_HARNESS_TOML.format(name="sample") + stores_toml
    )
    with pytest.raises(HarnessError) as excinfo:
        load_harness_definition(folder, HarnessSource.PROJECT)
    message = str(excinfo.value)
    assert str(folder / HARNESS_FILE_NAME) in message
    assert match in message


@pytest.mark.parametrize("entry", ["SAMPLE_*", "SAMPLE_?", "SAMPLE_[AB]"])
def test_load_harness_definition_accepts_wildcard_daemon_env_passthrough(
    tmp_path: Path, entry: str
) -> None:
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[daemons]]\nname = "web"\ncommand = ["a"]\n'
        + f'env_passthrough = ["{entry}"]\n'
    )
    folder = write_definition(tmp_path, "sample", toml)
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    assert definition.daemons[0].env_passthrough == (entry,)


@pytest.mark.parametrize(
    ("daemons_toml", "match"),
    [
        (
            '[[daemons]]\nname = "web"\n',
            "daemons[0].command must be a non-empty list of strings",
        ),
        (
            (
                '[[daemons]]\nname = "web"\ncommand = ["a"]\n'
                '[[daemons]]\nname = "web"\ncommand = ["b"]\n'
            ),
            "daemons[1].name 'web' is used more than once",
        ),
        (
            f'[[daemons]]\nname = "web"\ncommand = ["a"]\nport = {ROUTER_GUEST_PORT}\n',
            "reserved for the agent-circus router",
        ),
    ],
)
def test_load_harness_definition_reports_daemon_errors_with_file(
    tmp_path: Path, daemons_toml: str, match: str
) -> None:
    folder = write_definition(
        tmp_path, "sample", MINIMAL_HARNESS_TOML.format(name="sample") + daemons_toml
    )
    with pytest.raises(HarnessError) as excinfo:
        load_harness_definition(folder, HarnessSource.PROJECT)
    message = str(excinfo.value)
    assert str(folder / HARNESS_FILE_NAME) in message
    assert match in message


def test_load_harness_definition_rejects_literal_daemon_env_passthrough(
    tmp_path: Path,
) -> None:
    toml = (
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[[daemons]]\nname = "web"\ncommand = ["a"]\n'
        + 'env_passthrough = ["OPENAI_API_KEY"]\n'
    )
    folder = write_definition(tmp_path, "sample", toml)
    with pytest.raises(HarnessError) as excinfo:
        load_harness_definition(folder, HarnessSource.PROJECT)
    message = str(excinfo.value)
    assert str(folder / HARNESS_FILE_NAME) in message
    assert (
        "daemons.web.env_passthrough: 'OPENAI_API_KEY' must be a pattern; "
        'use "re:^OPENAI_API_KEY$"'
    ) in message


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
    assert definition.daemons == ()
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
