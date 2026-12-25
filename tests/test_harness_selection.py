"""Tests for harness locations and the harness selection."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

from agent_circus import harness
from agent_circus.config import CONFIG_DIR_NAME, HarnessesConfig
from agent_circus.exceptions import HarnessError
from agent_circus.harness import (
    HarnessDefinition,
    HarnessSource,
    SelectedHarness,
    SelectedHarnesses,
    SettingDefinition,
    available_harness_names,
    find_harness,
    harness_locations,
    resolve_harness_settings,
    select_harnesses,
)

#: [versions], [commands], [env], and the mapping tables of a full test
#: definition. Every "sample" occurrence is renamed per harness with
#: ``replace("sample", name)``, so two copies of this template never
#: clash.
FULL_TOML_TEMPLATE = (
    MINIMAL_HARNESS_TOML.format(name="sample")
    + """
[versions]
sample = "1.0.0"
sample-acp = "0.1.0"

[commands]
sample = "node_modules/.bin/sample"
sample-acp = "node_modules/.bin/sample-acp"

[env]
sample_option = "on"

[[config_mounts]]
host = "~/.sample"
guest = "/root/.sample"

[[config_copies]]
host = "~/.sample.json"
guest = "/root/.sample.json"

[[skill_mounts]]
host = "~/.sample/skills"
guest = "/root/.sample/skills"
"""
)

#: Definition with one command link, for the command clash test.
COMMAND_TOML_TEMPLATE = (
    MINIMAL_HARNESS_TOML.format(name="sample")
    + """
[commands]
sample = "node_modules/.bin/sample"
"""
)

#: Definition with one config mount, for the guest path clash test.
MAPPING_TOML_TEMPLATE = (
    MINIMAL_HARNESS_TOML.format(name="sample")
    + """
[[config_mounts]]
host = "~/.sample"
guest = "/root/.sample"
"""
)


@pytest.fixture
def builtin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the built-in location at an empty test folder."""
    folder = tmp_path / "builtin-harnesses"
    folder.mkdir()
    monkeypatch.setattr(harness, "BUILTIN_HARNESS_DIR", folder)
    return folder


def test_harness_locations_order_project_user_builtin(tmp_path: Path) -> None:
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    locations = harness_locations(tmp_path / "ws", environ)
    assert locations == (
        (HarnessSource.PROJECT, tmp_path / "ws" / CONFIG_DIR_NAME / "harnesses"),
        (
            HarnessSource.USER,
            tmp_path / "xdg" / "agent-circus" / "harnesses",
        ),
        (HarnessSource.BUILT_IN, harness.BUILTIN_HARNESS_DIR),
    )


def test_find_harness_prefers_project_over_user_over_builtin(
    tmp_path: Path, builtin_dir: Path
) -> None:
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    workspace = tmp_path / "ws"
    for source, root in (
        (HarnessSource.PROJECT, workspace / CONFIG_DIR_NAME / "harnesses"),
        (HarnessSource.USER, tmp_path / "xdg" / "agent-circus" / "harnesses"),
        (HarnessSource.BUILT_IN, builtin_dir),
    ):
        write_definition(
            root,
            "sample",
            MINIMAL_HARNESS_TOML.format(name="sample").replace(
                'description = "Test harness"', f'description = "{source}"'
            ),
        )
    definition = find_harness("sample", workspace, environ)
    assert isinstance(definition, HarnessDefinition)
    assert definition.source == HarnessSource.PROJECT
    assert definition.description == HarnessSource.PROJECT


def test_find_harness_does_not_fall_back_when_found_folder_is_broken(
    tmp_path: Path, builtin_dir: Path
) -> None:
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    workspace = tmp_path / "ws"
    broken = workspace / CONFIG_DIR_NAME / "harnesses" / "sample"
    broken.mkdir(parents=True)
    write_definition(builtin_dir, "sample")
    with pytest.raises(HarnessError, match=r"harness.toml"):
        find_harness("sample", workspace, environ)


def test_find_harness_fails_on_dangling_symlink_entry(
    tmp_path: Path, builtin_dir: Path
) -> None:
    """A dangling symlink at <location>/<name> fails in the loader instead
    of falling back to the next location."""
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    workspace = tmp_path / "ws"
    dangling = workspace / CONFIG_DIR_NAME / "harnesses" / "sample"
    dangling.parent.mkdir(parents=True)
    dangling.symlink_to(tmp_path / "nowhere")
    write_definition(builtin_dir, "sample")
    with pytest.raises(HarnessError, match="not a folder"):
        find_harness("sample", workspace, environ)


def test_find_harness_lists_available_names_when_missing(
    tmp_path: Path, builtin_dir: Path
) -> None:
    write_definition(builtin_dir, "alpha")
    write_definition(builtin_dir, "beta")
    with pytest.raises(
        HarnessError, match=r"No harness definition named 'sample'; available:"
    ) as excinfo:
        find_harness("sample", tmp_path / "ws")
    assert "alpha, beta" in str(excinfo.value)


def test_available_harness_names_skips_invalid_entries(
    tmp_path: Path, builtin_dir: Path
) -> None:
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    write_definition(builtin_dir, "ok")
    write_definition(builtin_dir, "Bad")
    write_definition(builtin_dir, "installer")
    (builtin_dir / "stale").write_text("not a folder")
    user_dir = tmp_path / "xdg" / "agent-circus" / "harnesses"
    write_definition(user_dir, "pi")
    write_definition(user_dir, "ok", toml_text=None)
    assert available_harness_names(tmp_path / "ws", environ) == ["ok", "pi"]


def test_select_harnesses_sorts_by_name_and_applies_pins(
    tmp_path: Path, builtin_dir: Path
) -> None:
    write_definition(builtin_dir, "zeta", FULL_TOML_TEMPLATE.replace("sample", "zeta"))
    write_definition(
        builtin_dir, "alpha", FULL_TOML_TEMPLATE.replace("sample", "alpha")
    )
    config = HarnessesConfig(
        enabled=("zeta", "alpha"),
        pins={"alpha": {"alpha": "2.0.0"}},
    )
    selection = select_harnesses(config, tmp_path / "ws")
    assert selection.names == ("alpha", "zeta")
    alpha = selection.get("alpha")
    assert alpha is not None
    assert alpha.versions == {"alpha": "2.0.0", "alpha-acp": "0.1.0"}
    zeta = selection.get("zeta")
    assert zeta is not None
    assert zeta.versions == {"zeta": "1.0.0", "zeta-acp": "0.1.0"}
    assert selection.is_selected("alpha")
    assert not selection.is_selected("beta")


def test_select_harnesses_returns_empty_selection_for_empty_list(
    tmp_path: Path,
) -> None:
    selection = select_harnesses(HarnessesConfig(enabled=()), tmp_path / "ws")
    assert selection.names == ()
    assert selection.harnesses == ()
    assert selection.command_owners() == {}
    assert selection.env() == {}
    assert selection.config_mounts() == []


def test_select_harnesses_checks_pins_of_disabled_harnesses(
    tmp_path: Path, builtin_dir: Path
) -> None:
    write_definition(
        builtin_dir, "alpha", FULL_TOML_TEMPLATE.replace("sample", "alpha")
    )
    config = HarnessesConfig(enabled=("alpha",), pins={"alpha": {"alpha": "2.0.0"}})
    selection = select_harnesses(config, tmp_path / "ws")
    assert selection.get("alpha") is not None
    # A pin for a harness that is not enabled is checked but has no effect.
    config = HarnessesConfig(enabled=(), pins={"alpha": {"alpha": "2.0.0"}})
    selection = select_harnesses(config, tmp_path / "ws")
    assert selection.names == ()


def test_select_harnesses_rejects_pin_for_unknown_harness(
    tmp_path: Path,
) -> None:
    config = HarnessesConfig(enabled=(), pins={"nope": {"nope": "1.0.0"}})
    with pytest.raises(
        HarnessError,
        match=r"harnesses\.nope\.versions: no harness definition named 'nope'",
    ):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_reports_broken_definition_behind_pin(
    tmp_path: Path, builtin_dir: Path
) -> None:
    """A pin for a broken definition names the definition error, not the
    unknown-harness message."""
    broken = tmp_path / "ws" / CONFIG_DIR_NAME / "harnesses" / "alpha"
    broken.mkdir(parents=True)
    config = HarnessesConfig(enabled=(), pins={"alpha": {"alpha": "2.0.0"}})
    with pytest.raises(
        HarnessError,
        match=r"harnesses\.alpha\.versions: .*harness.toml",
    ):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_rejects_unknown_version_key(
    tmp_path: Path, builtin_dir: Path
) -> None:
    write_definition(
        builtin_dir, "alpha", FULL_TOML_TEMPLATE.replace("sample", "alpha")
    )
    write_definition(builtin_dir, "plain")
    config = HarnessesConfig(enabled=(), pins={"alpha": {"nope": "1.0.0"}})
    with pytest.raises(
        HarnessError,
        match=r"harnesses\.alpha\.versions\.nope is not a version key of alpha; "
        r"known keys: alpha, alpha-acp",
    ):
        select_harnesses(config, tmp_path / "ws")
    config = HarnessesConfig(enabled=(), pins={"plain": {"nope": "1.0.0"}})
    with pytest.raises(HarnessError, match=r"known keys: none"):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_lists_daemons_in_name_and_file_order(
    tmp_path: Path, builtin_dir: Path
) -> None:
    for name in ("zeta", "alpha"):
        write_definition(
            builtin_dir,
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + f'[[daemons]]\nname = "{name}-web"\ncommand = ["run", "web"]\n'
            + f'[[daemons]]\nname = "{name}-api"\ncommand = ["run", "api"]\n',
        )
    selection = select_harnesses(
        HarnessesConfig(enabled=("zeta", "alpha")), tmp_path / "ws"
    )
    assert [
        (harness_name, daemon.name) for harness_name, daemon in selection.daemons()
    ] == [
        ("alpha", "alpha-web"),
        ("alpha", "alpha-api"),
        ("zeta", "zeta-web"),
        ("zeta", "zeta-api"),
    ]


def test_select_harnesses_lists_data_stores_in_name_and_file_order(
    tmp_path: Path, builtin_dir: Path
) -> None:
    for name in ("zeta", "alpha"):
        write_definition(
            builtin_dir,
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + f'[[data_stores]]\nname = "{name}-one"\n'
            + f'mount_path = "/var/lib/{name}-one"\nsize = "10G"\n'
            + f'[[data_stores]]\nname = "{name}-two"\n'
            + f'mount_path = "/var/lib/{name}-two"\nsize = "2G"\n',
        )
    selection = select_harnesses(
        HarnessesConfig(enabled=("zeta", "alpha")), tmp_path / "ws"
    )
    assert [
        (harness_name, store.name) for harness_name, store in selection.data_stores()
    ] == [
        ("alpha", "alpha-one"),
        ("alpha", "alpha-two"),
        ("zeta", "zeta-one"),
        ("zeta", "zeta-two"),
    ]


def test_select_harnesses_rejects_data_store_name_clash(
    tmp_path: Path, builtin_dir: Path
) -> None:
    for name in ("alpha", "beta"):
        write_definition(
            builtin_dir,
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + '[[data_stores]]\nname = "shared"\n'
            + f'mount_path = "/var/lib/{name}"\nsize = "10G"\n',
        )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    with pytest.raises(
        HarnessError,
        match=r"Harnesses alpha and beta both define the data store 'shared'",
    ):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_rejects_daemon_name_clash(
    tmp_path: Path, builtin_dir: Path
) -> None:
    for name in ("alpha", "beta"):
        write_definition(
            builtin_dir,
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + '[[daemons]]\nname = "web"\ncommand = ["run"]\n',
        )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    with pytest.raises(
        HarnessError, match=r"Harnesses alpha and beta both define the daemon 'web'"
    ):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_rejects_command_clash(
    tmp_path: Path, builtin_dir: Path
) -> None:
    for name in ("alpha", "beta"):
        write_definition(
            builtin_dir,
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + '[commands]\nsample = "bin/sample"\n',
        )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    with pytest.raises(
        HarnessError, match=r"alpha and beta both define the command link 'sample'"
    ):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_rejects_env_clash(tmp_path: Path, builtin_dir: Path) -> None:
    write_definition(
        builtin_dir,
        "alpha",
        MINIMAL_HARNESS_TOML.format(name="alpha") + '[env]\nshared = "x"\n',
    )
    write_definition(
        builtin_dir,
        "beta",
        MINIMAL_HARNESS_TOML.format(name="beta") + '[env]\nshared = "x"\n',
    )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    with pytest.raises(
        HarnessError,
        match=r"alpha and beta both set the environment variable 'shared'",
    ):
        select_harnesses(config, tmp_path / "ws")


def test_select_harnesses_rejects_guest_path_clash(
    tmp_path: Path, builtin_dir: Path
) -> None:
    # alpha and beta both map guest /root/.sample (config mount).
    for name in ("alpha", "beta"):
        write_definition(
            builtin_dir,
            name,
            MINIMAL_HARNESS_TOML.format(name=name)
            + '[[config_mounts]]\nhost = "~/.x"\nguest = "/root/.sample"\n',
        )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    with pytest.raises(
        HarnessError, match=r"alpha and beta both use the guest path /root/\.sample"
    ):
        select_harnesses(config, tmp_path / "ws")


def _write_settings_definition(tmp_path: Path, name: str, extra_toml: str) -> None:
    write_definition(
        tmp_path / CONFIG_DIR_NAME / "harnesses",
        name,
        MINIMAL_HARNESS_TOML.format(name=name) + extra_toml,
    )


def test_select_harnesses_rejects_unknown_setting_for_disabled_harness(
    tmp_path: Path, builtin_dir: Path
) -> None:
    _write_settings_definition(
        tmp_path,
        "alpha",
        """[settings.model]
description = "Model name"
""",
    )
    config = HarnessesConfig(enabled=(), settings={"alpha": {"nope": "x"}})
    with pytest.raises(
        HarnessError,
        match=(
            r"harnesses\.alpha\.settings\.nope is not a setting of alpha; "
            r"known settings: model"
        ),
    ):
        select_harnesses(config, tmp_path)


def test_select_harnesses_lists_none_for_harness_without_settings(
    tmp_path: Path, builtin_dir: Path
) -> None:
    write_definition(builtin_dir, "plain")
    config = HarnessesConfig(enabled=(), settings={"plain": {"nope": "x"}})
    with pytest.raises(
        HarnessError,
        match=r"harnesses\.plain\.settings\.nope is not a setting of plain; "
        r"known settings: none",
    ):
        select_harnesses(config, tmp_path)


@pytest.mark.parametrize("enabled", [(), ("alpha",)])
def test_select_harnesses_rejects_secret_value_without_printing_value(
    tmp_path: Path, builtin_dir: Path, enabled: tuple[str, ...]
) -> None:
    _write_settings_definition(
        tmp_path,
        "alpha",
        """[settings.token]
description = "Access token"
host_env = "ALPHA_TOKEN"
""",
    )
    config = HarnessesConfig(
        enabled=enabled, settings={"alpha": {"token": "super-secret-value"}}
    )
    with pytest.raises(HarnessError) as excinfo:
        select_harnesses(config, tmp_path)
    message = str(excinfo.value)
    assert message == (
        "harnesses.alpha.settings.token is a secret. Remove it from the "
        "configuration file and set the host variable ALPHA_TOKEN instead."
    )
    assert "super-secret-value" not in message


def test_resolve_harness_settings_uses_config_default_and_host_env(
    tmp_path: Path, builtin_dir: Path
) -> None:
    _write_settings_definition(
        tmp_path,
        "alpha",
        """[settings.model]
description = "Model name"
required = true

[settings.public_url]
description = "Public address"
default = "http://default"

[settings.token]
description = "Access token"
host_env = "ALPHA_TOKEN"

[settings.secret_required]
description = "Required secret"
host_env = "ALPHA_SECRET"
required = true
""",
    )
    config = HarnessesConfig(
        enabled=("alpha",),
        settings={"alpha": {"model": "configured", "public_url": ""}},
    )
    selection = select_harnesses(config, tmp_path)
    values, missing = resolve_harness_settings(
        config,
        selection,
        {"ALPHA_TOKEN": "host-token", "ALPHA_SECRET": "host-secret"},
    )
    assert values == {
        "alpha": {
            "model": "configured",
            "public_url": "http://default",
            "token": "host-token",
            "secret_required": "host-secret",
        }
    }
    assert missing == {}


def test_resolve_harness_settings_host_env_ignores_config_and_empty_values(
    tmp_path: Path, builtin_dir: Path
) -> None:
    _write_settings_definition(
        tmp_path,
        "alpha",
        """[settings.token]
description = "Access token"
host_env = "ALPHA_TOKEN"
""",
    )
    definition = harness.find_harness("alpha", tmp_path, None)
    selection = SelectedHarnesses(
        (SelectedHarness(definition=definition, versions={}),)
    )
    config = HarnessesConfig(settings={"alpha": {"token": "file-value"}})
    values, missing = resolve_harness_settings(
        config, selection, {"ALPHA_TOKEN": "host-value"}
    )
    assert values == {"alpha": {"token": "host-value"}}
    assert missing == {}
    values, missing = resolve_harness_settings(config, selection, {"ALPHA_TOKEN": ""})
    assert values == {}
    assert missing == {}


def test_resolve_harness_settings_empty_default_counts_as_not_set(
    tmp_path: Path, builtin_dir: Path
) -> None:
    write_definition(tmp_path / CONFIG_DIR_NAME / "harnesses", "alpha")
    definition = harness.find_harness("alpha", tmp_path, None)
    definition = dataclasses.replace(
        definition,
        settings=(
            SettingDefinition(
                name="empty_default",
                description="Empty default",
                default="",
            ),
        ),
    )
    selection = SelectedHarnesses(
        (SelectedHarness(definition=definition, versions={}),)
    )
    config = HarnessesConfig(enabled=("alpha",))
    values, missing = resolve_harness_settings(config, selection, {})
    assert values == {}
    assert missing == {}


def test_resolve_harness_settings_reports_missing_required_settings(
    tmp_path: Path, builtin_dir: Path
) -> None:
    _write_settings_definition(
        tmp_path,
        "alpha",
        """[settings.model]
description = "Model name"
required = true

[settings.webapp_password]
description = "Password"
host_env = "ALPHA_PASSWORD"
required = true

[settings.public_url]
description = "Public address"
""",
    )
    _write_settings_definition(
        tmp_path,
        "beta",
        """[settings.token]
description = "Access token"
required = true
""",
    )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    selection = select_harnesses(config, tmp_path)
    values, missing = resolve_harness_settings(
        config, selection, {"ALPHA_PASSWORD": ""}
    )
    assert values == {}
    assert {name: [item.name for item in items] for name, items in missing.items()} == {
        "alpha": ["model", "webapp_password"],
        "beta": ["token"],
    }
    assert [item.description for item in missing["alpha"]] == [
        "Model name",
        "Password",
    ]


def test_version_env_uses_upper_case_names(tmp_path: Path, builtin_dir: Path) -> None:
    write_definition(builtin_dir, "pi", FULL_TOML_TEMPLATE.replace("sample", "pi"))
    config = HarnessesConfig(
        enabled=("pi",), pins={"pi": {"pi": "2.1.0", "pi-acp": "0.2.0"}}
    )
    selection = select_harnesses(config, tmp_path / "ws")
    selected = selection.get("pi")
    assert selected is not None
    assert selected.version_env() == {
        "HARNESS_VERSION_PI": "2.1.0",
        "HARNESS_VERSION_PI_ACP": "0.2.0",
    }


def test_selected_harnesses_lists_follow_name_order(
    tmp_path: Path, builtin_dir: Path
) -> None:
    for name in ("alpha", "zeta"):
        toml = (
            FULL_TOML_TEMPLATE.replace("sample", name)
            + '[[config_mounts]]\nhost = "~/.second"\n'
            f'guest = "/root/.{name}-second"\n'
        )
        write_definition(builtin_dir, name, toml)
    selection = select_harnesses(
        HarnessesConfig(enabled=("zeta", "alpha")), tmp_path / "ws"
    )
    assert [(name, mapping.guest) for name, mapping in selection.config_mounts()] == [
        ("alpha", "/root/.alpha"),
        ("alpha", "/root/.alpha-second"),
        ("zeta", "/root/.zeta"),
        ("zeta", "/root/.zeta-second"),
    ]
    assert [(name, mapping.guest) for name, mapping in selection.config_copies()] == [
        ("alpha", "/root/.alpha.json"),
        ("zeta", "/root/.zeta.json"),
    ]
    assert [(name, mapping.guest) for name, mapping in selection.skill_mounts()] == [
        ("alpha", "/root/.alpha/skills"),
        ("zeta", "/root/.zeta/skills"),
    ]
    assert selection.env() == {"alpha_option": "on", "zeta_option": "on"}
    assert selection.command_owners() == {
        "alpha": "alpha",
        "alpha-acp": "alpha",
        "zeta": "zeta",
        "zeta-acp": "zeta",
    }


def test_selected_harnesses_env_clash_checked_even_with_same_value(
    tmp_path: Path, builtin_dir: Path
) -> None:
    toml = MINIMAL_HARNESS_TOML.format(name="alpha") + '[env]\nSAME = "x"\n'
    write_definition(builtin_dir, "alpha", toml)
    write_definition(
        builtin_dir,
        "beta",
        MINIMAL_HARNESS_TOML.format(name="beta") + '[env]\nSAME = "x"\n',
    )
    config = HarnessesConfig(enabled=("alpha", "beta"))
    with pytest.raises(
        HarnessError, match=r"alpha and beta both set the environment variable 'SAME'"
    ):
        select_harnesses(config, tmp_path / "ws")
