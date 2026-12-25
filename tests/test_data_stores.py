"""Tests for project data stores."""

import json
import logging
import re
from pathlib import Path

import pytest
import typer
from fake_gateway import FakeGateway, sandbox_entry, saved_config_spec
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import (
    _boot_settings_sdk,
    _resolve_data_volumes,
    _sandbox_data_volumes,
    app,
)
from agent_circus.config import (
    AgentCircusConfig,
    DataStoreConfig,
    data_volume_name,
    guest_paths_overlap,
    parse_config,
    sandbox_name_for_workspace,
)
from agent_circus.exceptions import ConfigurationError, MsbCommandError
from agent_circus.sandbox import VolumeInfo, parse_inspect_named_volumes

runner = CliRunner()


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


def _write_data_store_config(workspace: Path, text: str) -> None:
    """Write a project configuration under ``.agent-circus``."""
    config_dir = workspace / ".agent-circus"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text(text)


TWO_DATA_STORES_CONFIG = (
    "[git]\n"
    "worktree_mirror = false\n"
    "[[data_stores]]\n"
    'name = "hermes-home"\n'
    'mount_path = "/var/lib/hermes"\n'
    'size = "10G"\n'
    "[[data_stores]]\n"
    'name = "cache"\n'
    'mount_path = "/var/cache/app"\n'
    'size = "2G"\n'
)


def test_resolve_data_volumes_returns_empty_without_calling_msb(monkeypatch):
    gateway = FakeGateway()
    called = False

    async def list_volumes():
        nonlocal called
        called = True
        raise AssertionError("list_volumes must not be called without stores")

    monkeypatch.setattr(gateway, "list_volumes", list_volumes)
    config = parse_config({})
    assert _resolve_data_volumes(gateway, config, "agents-foo", []) == []
    assert not called


def test_resolve_data_volumes_rejects_overlap_with_existing_mount(capsys):
    gateway = FakeGateway()
    config = parse_config({"data_stores": [valid_store(mount_path="/data")]})
    with pytest.raises(typer.Exit) as excinfo:
        _resolve_data_volumes(gateway, config, "agents-foo", ["/data/x"])
    assert excinfo.value.exit_code == 1
    err = capsys.readouterr().err
    assert (
        "Error: data store 'hermes-home': mount path /data overlaps the mount /data/x"
        in err
    )


def test_resolve_data_volumes_uses_configured_sizes_when_list_fails(
    monkeypatch, caplog
):
    gateway = FakeGateway()

    async def list_volumes():
        raise MsbCommandError("msb volume list failed", returncode=1)

    monkeypatch.setattr(gateway, "list_volumes", list_volumes)
    config = parse_config({"data_stores": [valid_store()]})
    with caplog.at_level(logging.DEBUG, logger="agent_circus.cli"):
        result = _resolve_data_volumes(gateway, config, "agents-foo", [])
    assert result == [("agents-foo.data.hermes-home", "/var/lib/hermes", 10240)]
    assert any(
        "Could not list msb volumes" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG
    )


def test_resolve_data_volumes_logs_creation_for_missing_volume(caplog):
    gateway = FakeGateway()
    config = parse_config({"data_stores": [valid_store()]})
    with caplog.at_level(logging.INFO, logger="agent_circus.cli"):
        result = _resolve_data_volumes(gateway, config, "agents-foo", [])
    assert result == [("agents-foo.data.hermes-home", "/var/lib/hermes", 10240)]
    assert (
        "Creating data store hermes-home (10G) as volume agents-foo.data.hermes-home."
    ) in [record.getMessage() for record in caplog.records]


def test_resolve_data_volumes_rejects_non_disk_volume(capsys):
    gateway = FakeGateway()
    volume = "agents-foo.data.hermes-home"
    gateway.volumes = [VolumeInfo(name=volume, kind="dir")]
    config = parse_config({"data_stores": [valid_store()]})
    with pytest.raises(typer.Exit) as excinfo:
        _resolve_data_volumes(gateway, config, "agents-foo", [])
    assert excinfo.value.exit_code == 1
    err = capsys.readouterr().err
    assert volume in err
    assert "delete" not in err.lower()
    assert "volume rm" not in err


def test_resolve_data_volumes_warns_and_uses_existing_size(caplog):
    gateway = FakeGateway()
    volume = "agents-foo.data.hermes-home"
    gateway.volumes = [
        VolumeInfo(name=volume, kind="disk", capacity_bytes=5 * 1024 * 1024 * 1024)
    ]
    config = parse_config({"data_stores": [valid_store(size="10G")]})
    with caplog.at_level(logging.WARNING, logger="agent_circus.cli"):
        result = _resolve_data_volumes(gateway, config, "agents-foo", [])
    assert result == [(volume, "/var/lib/hermes", 5120)]
    warning = (
        "Data store hermes-home has 5G, but the configuration says 10G. "
        "The size of an existing store cannot change, so agent-circus uses 5G."
    )
    assert warning in [record.getMessage() for record in caplog.records]


def test_boot_settings_sdk_passes_data_volumes(tmp_path):
    config = parse_config({})
    data_volumes = [("agents-foo.data.x", "/var/lib/x", 1024)]
    settings = _boot_settings_sdk(
        config,
        tmp_path,
        None,
        image="img:1",
        sandbox_mounts=[(str(tmp_path), "/workspace")],
        shadow_masks=[],
        port_forwards=(),
        docker_volume=None,
        uv_environment=None,
        data_volumes=data_volumes,
    )
    assert settings["data_volumes"] == data_volumes


def test_up_passes_data_stores_to_boot(tmp_path, fake_msb, monkeypatch):
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    _write_data_store_config(tmp_path, TWO_DATA_STORES_CONFIG)
    name = sandbox_name_for_workspace(tmp_path)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert len(gateway.boot_calls) == 1
    assert gateway.boot_calls[0]["data_volumes"] == [
        (f"{name}.data.hermes-home", "/var/lib/hermes", 10240),
        (f"{name}.data.cache", "/var/cache/app", 2048),
    ]


@pytest.mark.parametrize("status", ["Running", "Stopped"])
def test_up_existing_sandbox_does_not_read_volume_list_for_stores(
    tmp_path, fake_msb, monkeypatch, status
):
    gateway = FakeGateway()
    name = sandbox_name_for_workspace(tmp_path)
    gateway.sandboxes = [sandbox_entry(name, status)]
    gateway.saved_config_results[name] = saved_config_spec(
        workspace=str(tmp_path), ports=[]
    )
    list_calls: list[str] = []

    async def list_volumes():
        list_calls.append("list")
        return []

    monkeypatch.setattr(gateway, "list_volumes", list_volumes)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    _write_data_store_config(tmp_path, TWO_DATA_STORES_CONFIG)

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert list_calls == []
    assert gateway.boot_calls == []


def test_up_rejects_data_store_that_overlaps_mount(tmp_path, fake_msb, monkeypatch):
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    share = tmp_path / "share"
    share.mkdir()
    _write_data_store_config(
        tmp_path,
        "[msb.mounts]\n"
        '"." = "/workspace"\n'
        f'"{share}" = "/mnt/share"\n'
        "[git]\nworktree_mirror = false\n"
        "[[data_stores]]\n"
        'name = "hermes-home"\n'
        'mount_path = "/mnt/share/sub"\n'
        'size = "10G"\n',
    )

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "data store 'hermes-home': mount path /mnt/share/sub "
        "overlaps the mount /mnt/share" in result.output
    )
    assert gateway.boot_calls == []


def test_up_boots_with_existing_data_store_size(tmp_path, fake_msb, monkeypatch):
    gateway = FakeGateway()
    name = sandbox_name_for_workspace(tmp_path)
    volume = f"{name}.data.hermes-home"
    gateway.volumes = [
        VolumeInfo(name=volume, kind="disk", capacity_bytes=5 * 1024 * 1024 * 1024)
    ]
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    _write_data_store_config(
        tmp_path,
        "[git]\nworktree_mirror = false\n"
        "[[data_stores]]\n"
        'name = "hermes-home"\n'
        'mount_path = "/var/lib/hermes"\n'
        'size = "10G"\n',
    )

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert gateway.boot_calls[0]["data_volumes"] == [(volume, "/var/lib/hermes", 5120)]


def _failing_boot_gateway(monkeypatch, error_message: str) -> FakeGateway:
    gateway = FakeGateway()

    async def failing_boot(name: str, **kwargs: object) -> None:
        gateway.boot_calls.append({"name": name, **kwargs})
        raise MsbCommandError(error_message, returncode=1)

    monkeypatch.setattr(gateway, "boot", failing_boot)
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    return gateway


def test_up_names_data_store_when_its_volume_is_already_attached(
    tmp_path, fake_msb, monkeypatch
):
    name = sandbox_name_for_workspace(tmp_path)
    volume = f"{name}.data.hermes-home"
    gateway = _failing_boot_gateway(
        monkeypatch,
        f'error: invalid config: volume "{volume}" is already attached',
    )
    _write_data_store_config(
        tmp_path,
        "[git]\nworktree_mirror = false\n"
        "[[data_stores]]\n"
        'name = "hermes-home"\n'
        'mount_path = "/var/lib/hermes"\n'
        'size = "10G"\n',
    )

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "Error: data store hermes-home is in use by another running sandbox. "
        "A disk volume can only be attached to one sandbox at a time. "
        "Stop the other sandbox and try again." in result.output
    )
    assert gateway.boot_calls[0]["docker_volume"] is None
    assert gateway.remove_calls == [name]


def test_up_names_docker_volume_when_store_volume_is_not_in_error(
    tmp_path, fake_msb, monkeypatch
):
    name = sandbox_name_for_workspace(tmp_path)
    gateway = _failing_boot_gateway(
        monkeypatch,
        f'error: invalid config: volume "{name}-docker" is already attached',
    )
    _write_data_store_config(
        tmp_path,
        "[msb.sandbox]\n"
        'docker_disk = "10G"\n'
        "docker_disk_persist = true\n"
        "[git]\n"
        "worktree_mirror = false\n"
        "[[data_stores]]\n"
        'name = "hermes-home"\n'
        'mount_path = "/var/lib/hermes"\n'
        'size = "10G"\n',
    )

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        f"Error: docker volume {name}-docker is in use by another running "
        "sandbox. A disk volume can only be attached to one sandbox at a "
        "time. Stop the other sandbox and try again." in result.output
    )
    assert gateway.remove_calls == [name]


def test_parse_inspect_named_volumes_returns_named_mounts():
    output = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [
                        {"type": "Bind", "host": "/host", "guest": "/workspace"},
                        {
                            "type": "Named",
                            "name": "agents-foo-docker",
                            "guest": "/var/lib/docker",
                        },
                        {
                            "type": "Named",
                            "name": "agents-foo.data.hermes-home",
                            "guest": "/var/lib/hermes",
                        },
                        {"type": "Owned", "storage": {"kind": "disk"}},
                        {"type": "Named", "guest": "/missing-name"},
                        {"type": "Named", "name": "missing-guest"},
                    ]
                }
            }
        }
    )
    assert parse_inspect_named_volumes(output) == {
        "/var/lib/docker": "agents-foo-docker",
        "/var/lib/hermes": "agents-foo.data.hermes-home",
    }


def test_parse_inspect_named_volumes_rejects_invalid_output():
    with pytest.raises(ConfigurationError):
        parse_inspect_named_volumes("not json")


def test_sandbox_data_volumes_returns_sorted_prefixed_volumes():
    gateway = FakeGateway()
    gateway.saved_config_results["agents-foo"] = {
        "spec": {
            "mounts": [
                {"type": "Named", "name": "agents-foo.data.b", "guest": "/data/b"},
                {"type": "Named", "name": "agents-foo-docker", "guest": "/docker"},
                {"type": "Named", "name": "agents-foo.data.a", "guest": "/data/a"},
                {
                    "type": "Named",
                    "name": "agents-foo-data.data.x",
                    "guest": "/data/x",
                },
                {"type": "Named", "name": "shared-cache", "guest": "/data/shared"},
            ]
        }
    }
    assert _sandbox_data_volumes(gateway, "agents-foo") == [
        "agents-foo.data.a",
        "agents-foo.data.b",
    ]


def test_sandbox_data_volumes_returns_none_when_saved_config_fails():
    gateway = FakeGateway()
    gateway.saved_config_errors["agents-foo"] = MsbCommandError(
        "msb inspect failed", returncode=1
    )
    assert _sandbox_data_volumes(gateway, "agents-foo") is None


def test_sandbox_data_volumes_returns_none_for_invalid_saved_config(monkeypatch):
    gateway = FakeGateway()

    async def invalid_saved_config(name: str) -> str:
        return "not json"

    monkeypatch.setattr(gateway, "saved_config", invalid_saved_config)
    assert _sandbox_data_volumes(gateway, "agents-foo") is None


def test_up_names_longest_data_store_volume_when_already_attached(
    tmp_path, fake_msb, monkeypatch
):
    name = sandbox_name_for_workspace(tmp_path)
    old_volume = f"{name}.data.home-old"
    _failing_boot_gateway(
        monkeypatch,
        f'error: invalid config: volume "{old_volume}" is already attached',
    )
    _write_data_store_config(
        tmp_path,
        "[git]\nworktree_mirror = false\n"
        "[[data_stores]]\n"
        'name = "home"\n'
        'mount_path = "/var/lib/home"\n'
        'size = "10G"\n'
        "[[data_stores]]\n"
        'name = "home-old"\n'
        'mount_path = "/var/lib/home-old"\n'
        'size = "10G"\n',
    )

    result = runner.invoke(app, ["up", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "Error: data store home-old is in use by another running sandbox."
        in result.output
    )
    assert "Error: data store home is in use" not in result.output
