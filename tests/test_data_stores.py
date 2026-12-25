"""Tests for project data stores."""

import logging
import re

import pytest

from agent_circus.config import (
    AgentCircusConfig,
    DataStoreConfig,
    data_volume_name,
    guest_paths_overlap,
    parse_config,
)
from agent_circus.exceptions import ConfigurationError


def valid_store(**overrides):
    """Return a valid ``[[data_stores]]`` entry."""
    entry = {
        "name": "hermes-home",
        "mount_path": "/var/lib/hermes",
        "size": "10G",
    }
    entry.update(overrides)
    return entry


def test_parse_config_without_data_stores_returns_empty_tuple():
    config = parse_config({})
    assert config.data_stores == ()


def test_parse_config_parses_valid_data_store():
    config = parse_config({"data_stores": [valid_store()]})
    assert config.data_stores == (
        DataStoreConfig(name="hermes-home", mount_path="/var/lib/hermes", size="10G"),
    )


def test_parse_config_accepts_valid_mount_paths():
    config = parse_config(
        {
            "data_stores": [
                valid_store(name="var-store", mount_path="/var/lib/hermes"),
                valid_store(name="root-store", mount_path="/root/state"),
            ]
        }
    )
    assert [store.mount_path for store in config.data_stores] == [
        "/var/lib/hermes",
        "/root/state",
    ]


def test_parse_config_accepts_sibling_mount_paths():
    config = parse_config(
        {
            "data_stores": [
                valid_store(name="first", mount_path="/data"),
                valid_store(name="second", mount_path="/data2"),
            ]
        }
    )
    assert [store.mount_path for store in config.data_stores] == ["/data", "/data2"]


@pytest.mark.parametrize(
    ("name", "message"),
    [
        pytest.param(
            "Hermes",
            "data_stores[0].name must match [a-z0-9][a-z0-9-]* (at most 40 characters)",
            id="uppercase",
        ),
        pytest.param(
            "",
            "data_stores[0].name must match [a-z0-9][a-z0-9-]* (at most 40 characters)",
            id="empty",
        ),
        pytest.param(
            "a" * 41,
            "data_stores[0].name must match [a-z0-9][a-z0-9-]* (at most 40 characters)",
            id="too-long",
        ),
    ],
)
def test_parse_config_rejects_invalid_data_store_name(name, message):
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config({"data_stores": [valid_store(name=name)]})


@pytest.mark.parametrize("key", ["services", "seed_from", "seed_mode"])
def test_parse_config_rejects_legacy_data_store_keys(key):
    message = (
        f"data_stores[0].{key} is from agent-circus 1.x and does not exist "
        "any more; see MIGRATING.md"
    )
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config({"data_stores": [valid_store(**{key: "value"})]})


def test_parse_config_rejects_unknown_data_store_key():
    with pytest.raises(
        ConfigurationError,
        match=re.escape("data_stores[0] has unknown key(s): bogus"),
    ):
        parse_config({"data_stores": [valid_store(bogus=1)]})


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        pytest.param(
            {},
            'data_stores[0].size is required, for example "10G"',
            id="missing",
        ),
        pytest.param(
            {"size": "10"},
            'data_stores[0].size must be at least 1G, for example "10G"',
            id="no-unit",
        ),
        pytest.param(
            {"size": "512M"},
            'data_stores[0].size must be at least 1G, for example "10G"',
            id="too-small",
        ),
        pytest.param(
            {"size": 10},
            'data_stores[0].size must be at least 1G, for example "10G"',
            id="not-string",
        ),
    ],
)
def test_parse_config_rejects_bad_data_store_size(overrides, message):
    entry = valid_store()
    if "size" not in overrides:
        del entry["size"]
    else:
        entry.update(overrides)
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config({"data_stores": [entry]})


@pytest.mark.parametrize(
    "path",
    [
        "relative",
        "/",
        "/data/",
        "/data/../etc",
        "/data//x",
        "/data/.",
        "/data/..",
    ],
)
def test_parse_config_rejects_non_normalized_data_store_mount_path(path):
    message = "data_stores[0].mount_path must be a normalized absolute path"
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config({"data_stores": [valid_store(mount_path=path)]})


@pytest.mark.parametrize(
    "path",
    [
        "/root/.hermes",
        "/data/a b",
        "/data/a:b",
        "/data/a.b",
    ],
)
def test_parse_config_rejects_disallowed_data_store_mount_path_characters(path):
    message = (
        f"data_stores[0].mount_path {path!r} can contain only letters, "
        'digits, "/", "_", and "-", because msb refuses other characters'
    )
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config({"data_stores": [valid_store(mount_path=path)]})


@pytest.mark.parametrize(
    "path",
    [
        "/bin",
        "/boot",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/opt",
        "/root",
        "/sbin",
        "/srv",
        "/tmp",
        "/var",
        "/var/lib",
        "/var/log",
        "/dev",
        "/proc",
        "/run",
        "/sys",
        "/usr",
        "/usr/local",
        "/opt/harnesses",
        "/opt/harnesses/foo",
        "/workspace",
        "/workspace/data",
        "/workspaces",
        "/workspaces/foo",
        "/var/lib/docker",
        "/var/lib/docker/x",
        "/var/lib/agent-circus",
        "/var/lib/agent-circus/foo",
    ],
)
def test_parse_config_rejects_reserved_data_store_mount_path(path):
    message = f"data_stores[0].mount_path {path!r} is reserved"
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config({"data_stores": [valid_store(mount_path=path)]})


def test_parse_config_rejects_duplicate_data_store_name():
    message = "data_stores[1].name 'hermes-home' is used more than once"
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config(
            {
                "data_stores": [
                    valid_store(),
                    valid_store(mount_path="/var/lib/hermes-two"),
                ]
            }
        )


def test_parse_config_rejects_overlapping_data_store_mount_paths():
    message = "data_stores[1].mount_path '/data/x' overlaps the store '/data'"
    with pytest.raises(ConfigurationError, match=re.escape(message)):
        parse_config(
            {
                "data_stores": [
                    valid_store(name="first", mount_path="/data"),
                    valid_store(name="second", mount_path="/data/x"),
                ]
            }
        )


def test_parse_config_rejects_data_stores_not_a_list():
    with pytest.raises(
        ConfigurationError, match=re.escape("data_stores must be a list of tables")
    ):
        parse_config({"data_stores": "nope"})


def test_parse_config_rejects_data_store_entry_not_a_table():
    with pytest.raises(
        ConfigurationError, match=re.escape("data_stores[0] must be a table")
    ):
        parse_config({"data_stores": ["nope"]})


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("/data", "/data", True),
        ("/data", "/data/x", True),
        ("/data/x", "/data", True),
        ("/data", "/data2", False),
        ("/data2", "/data", False),
        ("/data/x", "/data/xy", False),
    ],
)
def test_guest_paths_overlap(first, second, expected):
    assert guest_paths_overlap(first, second) is expected


def test_data_volume_name_uses_dot_data_infix():
    assert data_volume_name("agents-foo", "hermes-home") == (
        "agents-foo.data.hermes-home"
    )


def test_data_volume_name_distinguishes_similar_projects_and_stores():
    assert data_volume_name("agents-foo", "a-data-b") != data_volume_name(
        "agents-foo-data-a", "b"
    )


def test_parse_config_accepts_data_stores_top_level_key(caplog):
    """The data_stores key is supported again and gives no legacy warning."""
    from agent_circus.config import _WARNED_KEYS

    _WARNED_KEYS.clear()
    with caplog.at_level(logging.WARNING, logger="agent_circus.config"):
        config = parse_config({"data_stores": [valid_store()]})
    assert isinstance(config, AgentCircusConfig)
    assert not [r for r in caplog.records if "data_stores" in r.getMessage()]
