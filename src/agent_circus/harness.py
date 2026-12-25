"""Loading of harness definitions.

A harness definition is a folder that tells agent-circus how to install
one harness (an agent program and its ACP adapter). The folder holds a
``harness.toml`` file, the install script, and optional files such as
npm package manifests.

Definitions live in three locations: the project folder, the user
folder, and the built-in folder that ships with agent-circus. The first
location that has a folder with the harness name wins; agent-circus
never merges folders and never falls back to the next location when a
found folder is broken.

This module reads definitions and never installs anything.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from agent_circus.config import (
    _ENV_NAME_PATTERN,
    CONFIG_DIR_NAME,
    HARNESS_NAME_PATTERN,
    HARNESS_SETTING_NAME_PATTERN,
    RESERVED_HARNESS_NAMES,
    VERSION_KEY_PATTERN,
    VERSION_VALUE_PATTERN,
    AgentCircusConfig,
    DaemonConfig,
    DataStoreConfig,
    HarnessesConfig,
    HookConfig,
    _parse_daemons,
    _parse_data_stores,
    _parse_hook_table,
    effective_mounts,
    get_user_config_path,
    guest_paths_overlap,
)
from agent_circus.envs import is_literal_env_entry
from agent_circus.exceptions import ConfigurationError, HarnessError, OciError
from agent_circus.oci.state import ImageApiVersion, image_api_supported, parse_image_api
from agent_circus.system_skills import resolve_system_skill_mounts

logger = logging.getLogger(__name__)

#: File name of the definition inside a harness folder.
HARNESS_FILE_NAME = "harness.toml"
#: Folder of the built-in definitions in the package.
BUILTIN_HARNESS_DIR = Path(__file__).resolve().parent / "harnesses"
#: Name of the folder that holds definition folders in a location.
HARNESSES_DIR_NAME = "harnesses"
#: Folder in the guest that holds one prefix per harness.
HARNESS_GUEST_ROOT = "/opt/harnesses"
#: Guest folder of the system skill store; host mappings must not use it.
RESERVED_GUEST_DIR = "/root/.agents"
#: Link names of ``[commands]``: letters, digits, and ``._-``,
#: starting with a letter or digit.
COMMAND_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: Value of ``image_api``: ``"<major>"`` or ``"<major>.<minor>"``.
IMAGE_API_PATTERN = re.compile(r"[0-9]+(\.[0-9]+)?")

#: Top-level keys of ``harness.toml``.
_KNOWN_KEYS = frozenset(
    {
        "name",
        "description",
        "image_api",
        "install",
        "versions",
        "commands",
        "env",
        "config_mounts",
        "config_copies",
        "skill_mounts",
        "check",
        "hooks",
        "daemons",
        "data_stores",
        "settings",
    }
)
_REQUIRED_KEYS = ("name", "description", "image_api", "install")


class HarnessSource(StrEnum):
    """Where a harness definition was found."""

    PROJECT = "project"
    USER = "user"
    BUILT_IN = "built-in"


@dataclass(frozen=True)
class HostMapping:
    """A host/guest path pair of a harness definition.

    :ivar host: Host path as written in ``harness.toml``; it starts with
        ``~/`` and names a path below the user's home folder, for
        example ``~/.claude``.
    :ivar guest: Absolute guest path, for example ``/root/.claude``.
    """

    host: str
    guest: str

    @property
    def below_home(self) -> str:
        """Return the host path without the ``~/`` prefix."""
        return self.host[2:]

    def host_path(self, home: Path) -> Path:
        """Return the absolute host path for a home folder.

        :param home: Home folder of the user.
        :returns: The path below ``home`` that the mapping names.
        """
        return home / self.below_home


@dataclass(frozen=True)
class SettingDefinition:
    """One setting a harness declares in ``[settings.<name>]``.

    :ivar name: Setting name; matches ``[a-z][a-z0-9_]*`` and at most
        40 characters. The hook variable is ``HARNESS_SETTING_<NAME>``.
    :ivar description: One-line description for errors and
        ``harness list``.
    :ivar default: Value when the user sets none; ``None`` when there is
        no default.
    :ivar required: Stop a sandbox start when the value is missing.
    :ivar host_env: Host environment variable that holds a secret value;
        ``None`` when the value is not a secret.
    """

    name: str
    description: str
    default: str | None = None
    required: bool = False
    host_env: str | None = None


@dataclass(frozen=True)
class HarnessDefinition:
    """One harness definition, loaded from a ``harness.toml`` folder.

    :ivar name: Harness name; it equals the folder name.
    :ivar description: One-line description of the harness.
    :ivar path: Definition folder on disk.
    :ivar source: Location the definition was found in.
    :ivar image_api: Minimum base-image version the harness needs,
        inside that major version.
    :ivar install_file: Name of the install script, a regular file in
        :attr:`path`.
    :ivar versions: Default versions from ``[versions]``; a user pin
        replaces one of them later.
    :ivar commands: Link name -> path below the prefix. agent-circus
        links each name into the guest ``PATH`` so the user can start
        the harness by its command.
    :ivar env: Environment variables set for exec, hooks, and daemons
        when the harness is selected.
    :ivar config_mounts: Host folders mounted into the guest read-write.
        Mounts carry credentials (for example refreshed tokens) and are
        fixed at sandbox creation; a folder created later needs a
        sandbox re-create.
    :ivar config_copies: Host files copied into the guest one-way after
        each boot or start. Guest-side edits are lost on the next
        refresh; missing host files are skipped silently.
    :ivar skill_mounts: Host skill folders mounted into the guest
        read-only, so agents in the sandbox cannot change skills that
        also run on the host. Missing host folders are skipped.
    :ivar check_command: Command run after the install to check the
        result, or ``None`` when the harness has no ``[check]`` table.
    :ivar startup_hook: Startup hook of the harness, or ``None``.
    :ivar daemons: Daemons the harness brings when selected.
    :ivar data_stores: Data stores the harness brings when selected.
    :ivar settings: Settings the harness declares, in file order.
    """

    name: str
    description: str
    path: Path
    source: HarnessSource
    image_api: ImageApiVersion
    install_file: str
    versions: dict[str, str]
    commands: dict[str, str]
    env: dict[str, str]
    config_mounts: tuple[HostMapping, ...]
    config_copies: tuple[HostMapping, ...]
    skill_mounts: tuple[HostMapping, ...]
    check_command: tuple[str, ...] | None
    startup_hook: HookConfig | None
    daemons: tuple[DaemonConfig, ...] = ()
    data_stores: tuple[DataStoreConfig, ...] = ()
    settings: tuple[SettingDefinition, ...] = ()

    @property
    def prefix(self) -> str:
        """Return the guest folder the harness is installed below."""
        return f"{HARNESS_GUEST_ROOT}/{self.name}"

    def supports_image_api(self, version: ImageApiVersion) -> bool:
        """Return whether a base-image version fits this harness.

        :param version: Image-api version of the base image.
        :returns: ``True`` when the major version is the same and the
            version is not lower than the required minimum.
        """
        return image_api_supported(version, self.image_api)


def harness_locations(
    workspace: Path, environ: Mapping[str, str] | None = None
) -> tuple[tuple[HarnessSource, Path], ...]:
    """Return the definition locations in lookup order.

    The folders need not exist.

    :param workspace: Workspace directory of the project.
    :param environ: Host environment mapping; ``None`` uses the real
        environment for the user config lookup.
    :returns: ``(source, folder)`` pairs: project, user, built-in.
    """
    user_env = dict(environ) if environ is not None else None
    return (
        (HarnessSource.PROJECT, workspace / CONFIG_DIR_NAME / HARNESSES_DIR_NAME),
        (
            HarnessSource.USER,
            get_user_config_path(user_env).parent / HARNESSES_DIR_NAME,
        ),
        (HarnessSource.BUILT_IN, BUILTIN_HARNESS_DIR),
    )


def available_harness_names(
    workspace: Path, environ: Mapping[str, str] | None = None
) -> list[str]:
    """Return the harness names that exist in any location.

    Only sub-folders count. Entries with an invalid or reserved name are
    skipped with a debug log; a dangling symlink entry is skipped too,
    but a lookup of its name still fails in the loader (see
    :func:`find_harness`).

    :param workspace: Workspace directory of the project.
    :param environ: Host environment mapping for the user config lookup.
    :returns: Sorted, unique harness names over all locations.
    """
    names: set[str] = set()
    for source, folder in harness_locations(workspace, environ):
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if (
                not HARNESS_NAME_PATTERN.fullmatch(entry.name)
                or entry.name in RESERVED_HARNESS_NAMES
                or not entry.is_dir()
            ):
                logger.debug(
                    "Skipping invalid harness definition entry %s in %s",
                    entry,
                    source,
                )
                continue
            names.add(entry.name)
    return sorted(names)


def find_harness(
    name: str, workspace: Path, environ: Mapping[str, str] | None = None
) -> HarnessDefinition:
    """Load the harness definition of one name.

    The first location that has an entry with the name wins; the entry
    need not be a folder, and a broken entry fails the lookup. There is
    no fallback to the next location.

    :param name: Harness name to look up.
    :param workspace: Workspace directory of the project.
    :param environ: Host environment mapping for the user config lookup.
    :returns: The loaded definition.
    :raises HarnessError: When no location has the name (the message
        lists the available names), or the found definition is invalid.
    """
    for source, folder in harness_locations(workspace, environ):
        entry = folder / name
        if os.path.lexists(entry):
            return load_harness_definition(entry, source)
    available = available_harness_names(workspace, environ)
    raise HarnessError(
        f"No harness definition named {name!r}; available: {', '.join(available)}"
    )


def _reject_symlinks(folder: Path, label: str) -> None:
    """Reject a definition folder that holds anything but regular files
    and folders.

    Phase 4 hashes and copies the folder, so a symbolic link could make
    the copy escape the folder.

    :param folder: Definition folder to walk.
    :param label: Path named in the error messages.
    :raises HarnessError: When the folder holds a symbolic link or a
        file that is not a regular file.
    """
    if folder.is_symlink():
        raise HarnessError(f"{label}: the definition folder is a symbolic link")
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        for name in dirnames:
            path = Path(dirpath) / name
            if path.is_symlink():
                raise HarnessError(
                    f"{label}: the folder holds the symbolic link {path}"
                )
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                raise HarnessError(
                    f"{label}: the folder holds the symbolic link {path}"
                )
            if not path.is_file():
                raise HarnessError(f"{label}: {path} is not a regular file")


def _load_toml(folder: Path) -> tuple[Path, dict[str, Any]]:
    """Read and parse the ``harness.toml`` of a definition folder.

    :param folder: Definition folder.
    :returns: The file path and the parsed table.
    :raises HarnessError: When the file is missing or not valid TOML.
    """
    path = folder / HARNESS_FILE_NAME
    if not path.is_file():
        raise HarnessError(
            f"{path}: the file is missing; a harness definition needs a "
            f"{HARNESS_FILE_NAME} file"
        )
    try:
        with path.open("rb") as stream:
            return path, tomllib.load(stream)
    except tomllib.TOMLDecodeError as error:
        raise HarnessError(f"{path} is not valid TOML: {error}") from error


def _plain_file_error(folder: Path, value: Any, label: str) -> str | None:
    """Return the error message for a bad file reference, or ``None``.

    :param folder: Definition folder the file must be in.
    :param value: Raw value of the ``file`` key.
    :param label: Config key label, for example ``[install] file``.
    :returns: The message, or ``None`` when the value names a regular
        file in the folder.
    """
    if not isinstance(value, str) or not value or "/" in value or value in (".", ".."):
        return f"{label} must be a plain file name, not {value!r}"
    path = folder / value
    if path.is_symlink() or not path.is_file():
        return f"{label} names the missing file {value!r}"
    return None


def _parse_versions(raw: Any, toml: Path) -> dict[str, str]:
    """Parse the ``[versions]`` table of a harness definition.

    :param raw: Raw table value, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: Version key -> default version.
    :raises HarnessError: When a key or value has a wrong format.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HarnessError(f"{toml}: versions must be a table")
    versions: dict[str, str] = {}
    for key, value in raw.items():
        if not VERSION_KEY_PATTERN.fullmatch(key):
            raise HarnessError(f"{toml}: versions.{key} is not a valid version key")
        if not isinstance(value, str) or not VERSION_VALUE_PATTERN.fullmatch(value):
            raise HarnessError(
                f'{toml}: versions.{key} must be a version such as "1.2.3" or "latest"'
            )
        versions[key] = value
    return versions


def _parse_settings(raw: Any, toml: Path) -> tuple[SettingDefinition, ...]:
    """Parse the ``[settings]`` table of a harness definition.

    :param raw: Raw table value, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The parsed settings in file order.
    :raises HarnessError: When a setting name, table, or field is
        invalid.
    """
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise HarnessError(f"{toml}: settings must be a table")
    settings: list[SettingDefinition] = []
    known_keys = ("description", "default", "required", "host_env")
    for name, value in raw.items():
        if not HARNESS_SETTING_NAME_PATTERN.fullmatch(name):
            raise HarnessError(
                f"{toml}: settings.{name} is not a valid setting name; use "
                'lowercase letters, digits, and "_"'
            )
        if not isinstance(value, dict):
            raise HarnessError(f"{toml}: settings.{name} must be a table")
        unknown = sorted(key for key in value if key not in known_keys)
        if unknown:
            raise HarnessError(
                f"{toml}: settings.{name} has unknown key(s): {', '.join(unknown)}"
            )
        description = value.get("description")
        if (
            not isinstance(description, str)
            or not description
            or "\n" in description
            or "\r" in description
        ):
            raise HarnessError(
                f"{toml}: settings.{name}.description must be one line of text"
            )
        default: str | None = None
        if "default" in value:
            default = value["default"]
            if not isinstance(default, str) or not default:
                raise HarnessError(
                    f"{toml}: settings.{name}.default must be a non-empty string"
                )
        required = False
        if "required" in value:
            required = value["required"]
            if not isinstance(required, bool):
                raise HarnessError(
                    f"{toml}: settings.{name}.required must be true or false"
                )
        host_env: str | None = None
        if "host_env" in value:
            host_env = value["host_env"]
            if not isinstance(host_env, str) or not _ENV_NAME_PATTERN.fullmatch(
                host_env
            ):
                raise HarnessError(
                    f"{toml}: settings.{name}.host_env is not a valid "
                    "environment variable name"
                )
        if default is not None and host_env is not None:
            raise HarnessError(
                f"{toml}: settings.{name} cannot have both default and host_env"
            )
        if default is not None and required:
            raise HarnessError(
                f"{toml}: settings.{name} cannot have both default and required"
            )
        settings.append(
            SettingDefinition(
                name=name,
                description=description,
                default=default,
                required=required,
                host_env=host_env,
            )
        )
    return tuple(settings)


def _parse_commands(raw: Any, toml: Path) -> dict[str, str]:
    """Parse the ``[commands]`` table of a harness definition.

    :param raw: Raw table value, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: Link name -> path below the prefix.
    :raises HarnessError: When a link name or target has a wrong format.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HarnessError(f"{toml}: commands must be a table")
    commands: dict[str, str] = {}
    for key, value in raw.items():
        if not COMMAND_NAME_PATTERN.fullmatch(key):
            raise HarnessError(f"{toml}: commands.{key} is not a valid command name")
        if not isinstance(value, str) or value.startswith("/"):
            raise HarnessError(
                f"{toml}: commands.{key} must be a relative path below the prefix"
            )
        if any(part in ("", ".", "..") for part in value.split("/")):
            raise HarnessError(
                f"{toml}: commands.{key} must be a relative path below the prefix, "
                f"not {value!r}"
            )
        commands[key] = value
    return commands


def _parse_env(raw: Any, toml: Path) -> dict[str, str]:
    """Parse the ``[env]`` table of a harness definition.

    :param raw: Raw table value, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: Environment variable name -> value.
    :raises HarnessError: When a name is not a valid environment
        variable name or a value is not a string.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HarnessError(f"{toml}: env must be a table")
    env: dict[str, str] = {}
    for key, value in raw.items():
        if not _ENV_NAME_PATTERN.fullmatch(key):
            raise HarnessError(
                f"{toml}: env.{key} is not a valid environment variable name"
            )
        if not isinstance(value, str):
            raise HarnessError(f"{toml}: env.{key} must be a string")
        env[key] = value
    return env


def _parse_mapping(table: Any, key: str, toml: Path) -> HostMapping:
    """Parse one ``[[config_mounts]]``-style table.

    :param table: Raw table value.
    :param key: Config key label, for example ``config_mounts``.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The parsed host/guest pair.
    :raises HarnessError: When the table or one of the paths is invalid.
    """
    if not isinstance(table, dict) or set(table) != {"host", "guest"}:
        raise HarnessError(
            f"{toml}: every {key} entry must hold exactly the keys host and guest"
        )
    host = table["host"]
    guest = table["guest"]
    if not isinstance(host, str) or not host.startswith("~/") or host == "~/":
        raise HarnessError(
            f'{toml}: {key}.host must start with "~/" and name a path below '
            f"the user's home folder, not {host!r}"
        )
    if ".." in host[2:].split("/"):
        raise HarnessError(f"{toml}: {key}.host must not contain a '..' part: {host!r}")
    if not isinstance(guest, str) or not guest.startswith("/"):
        raise HarnessError(
            f"{toml}: {key}.guest must be an absolute guest path, not {guest!r}"
        )
    parts = guest.split("/")[1:]
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise HarnessError(
            f"{toml}: {key}.guest must be an absolute guest path without empty "
            f"or '..' parts, not {guest!r}"
        )
    if guest == RESERVED_GUEST_DIR or guest.startswith(RESERVED_GUEST_DIR + "/"):
        raise HarnessError(
            f"{toml}: {key}.guest must not use {RESERVED_GUEST_DIR}; that "
            "folder belongs to the read-only system skill store"
        )
    return HostMapping(host=host, guest=guest)


def _parse_mappings(raw: Any, key: str, toml: Path) -> tuple[HostMapping, ...]:
    """Parse one host-mapping array of a harness definition.

    :param raw: Raw array of tables, or ``None`` when absent.
    :param key: Config key label, for example ``config_mounts``.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The parsed host/guest pairs, in file order.
    :raises HarnessError: When an entry is invalid.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise HarnessError(f"{toml}: {key} must be an array of tables")
    mappings = tuple(_parse_mapping(table, key, toml) for table in raw)
    return mappings


def _parse_check(raw: Any, toml: Path) -> tuple[str, ...] | None:
    """Parse the ``[check]`` table of a harness definition.

    :param raw: Raw table value, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The check command, or ``None`` when absent.
    :raises HarnessError: When the table is malformed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"command"}:
        raise HarnessError(f"{toml}: check must be a table with only the key command")
    command = raw["command"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(word, str) and word for word in command)
    ):
        raise HarnessError(
            f"{toml}: check.command must be a non-empty list of non-empty strings"
        )
    return tuple(command)


def _parse_hooks(raw: Any, folder: Path, toml: Path) -> HookConfig | None:
    """Parse the ``[hooks]`` table of a harness definition.

    Only ``hooks.startup`` exists. Its value must be a table; an inline
    script (a plain string) is not allowed in a definition. When the
    hook names a ``file``, the file must be a regular file in the
    definition folder.

    :param raw: Raw table value, or ``None`` when absent.
    :param folder: Definition folder the hook file must be in.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The startup hook, or ``None`` when absent.
    :raises HarnessError: When the table is malformed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"startup"}:
        raise HarnessError(f"{toml}: hooks must be a table with only the key startup")
    value = raw["startup"]
    if not isinstance(value, dict):
        raise HarnessError(
            f"{toml}: hooks.startup must be a table; an inline script is "
            "not allowed in a harness definition"
        )
    try:
        hook = _parse_hook_table("startup", "hooks.startup", value)
    except ConfigurationError as error:
        raise HarnessError(f"{toml}: {error}") from error
    if hook.file is not None:
        problem = _plain_file_error(folder, hook.file, f"{toml}: hooks.startup file")
        if problem is not None:
            raise HarnessError(problem)
    return hook


def _parse_harness_daemons(raw: Any, toml: Path) -> tuple[DaemonConfig, ...]:
    """Parse the ``[[daemons]]`` array of a harness definition.

    Harness daemon ``env_passthrough`` entries must be patterns, so an
    unset host variable does not stop the registration of all daemons.

    :param raw: Raw array of tables, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The parsed daemons in file order.
    :raises HarnessError: When an entry is invalid or an
        ``env_passthrough`` entry is not a pattern.
    """
    try:
        daemons = _parse_daemons(raw)
    except ConfigurationError as error:
        raise HarnessError(f"{toml}: {error}") from error
    for daemon in daemons:
        for entry in daemon.env_passthrough:
            if is_literal_env_entry(entry):
                raise HarnessError(
                    f"{toml}: daemons.{daemon.name}.env_passthrough: "
                    f'{entry!r} must be a pattern; use "re:^{entry}$"'
                )
    return daemons


def _parse_harness_data_stores(raw: Any, toml: Path) -> tuple[DataStoreConfig, ...]:
    """Parse the ``[[data_stores]]`` array of a harness definition.

    :param raw: Raw array of tables, or ``None`` when absent.
    :param toml: Path of the ``harness.toml``, used in error messages.
    :returns: The parsed data stores in file order.
    :raises HarnessError: When an entry is invalid.
    """
    try:
        return _parse_data_stores(raw)
    except ConfigurationError as error:
        raise HarnessError(f"{toml}: {error}") from error


def load_harness_definition(folder: Path, source: HarnessSource) -> HarnessDefinition:
    """Load one harness definition from its folder.

    The loader is strict: unknown keys, wrong types, and broken file
    references fail. The folder is never modified.

    :param folder: Definition folder; its name is the harness name.
    :param source: Location the definition was found in.
    :returns: The parsed definition.
    :raises HarnessError: When the folder name is invalid, the folder
        holds a symbolic link or a non-regular file, ``harness.toml`` is
        missing or invalid, or any table breaks the definition rules.
    """
    label = str(folder)
    if not folder.is_dir():
        raise HarnessError(f"{label}: the harness definition is not a folder")
    if not HARNESS_NAME_PATTERN.fullmatch(folder.name):
        raise HarnessError(f"{label}: {folder.name!r} is not a valid harness name")
    if folder.name in RESERVED_HARNESS_NAMES:
        raise HarnessError(f"{label}: {folder.name!r} is a reserved harness name")
    _reject_symlinks(folder, label)
    toml, data = _load_toml(folder)
    unknown = sorted(key for key in data if key not in _KNOWN_KEYS)
    if unknown:
        raise HarnessError(f"{toml}: unknown key(s): {', '.join(unknown)}")
    missing = [key for key in _REQUIRED_KEYS if key not in data]
    if missing:
        raise HarnessError(f"{toml}: missing key(s): {', '.join(missing)}")
    name = data["name"]
    if not isinstance(name, str) or name != folder.name:
        raise HarnessError(
            f"{toml}: name {name!r} must equal the folder name {folder.name!r}"
        )
    description = data["description"]
    if not isinstance(description, str) or not description:
        raise HarnessError(f"{toml}: description must be a non-empty string")
    image_api_raw = data["image_api"]
    if not isinstance(image_api_raw, str) or not IMAGE_API_PATTERN.fullmatch(
        image_api_raw
    ):
        raise HarnessError(
            f'{toml}: image_api must be "<major>" or "<major>.<minor>", '
            f"not {image_api_raw!r}"
        )
    try:
        image_api = parse_image_api(image_api_raw)
    except OciError as error:
        # The regex above allows leading zeros, which parse_image_api rejects.
        raise HarnessError(f"{toml}: image_api: {error}") from error
    install_raw = data["install"]
    if not isinstance(install_raw, dict) or set(install_raw) != {"file"}:
        raise HarnessError(f"{toml}: install must be a table with only the key file")
    problem = _plain_file_error(folder, install_raw["file"], f"{toml}: [install] file")
    if problem is not None:
        raise HarnessError(problem)
    install_file = install_raw["file"]
    config_mounts = _parse_mappings(data.get("config_mounts"), "config_mounts", toml)
    config_copies = _parse_mappings(data.get("config_copies"), "config_copies", toml)
    skill_mounts = _parse_mappings(data.get("skill_mounts"), "skill_mounts", toml)
    guests = [m.guest for m in (*config_mounts, *config_copies, *skill_mounts)]
    duplicates = sorted({guest for guest in guests if guests.count(guest) > 1})
    if duplicates:
        raise HarnessError(f"{toml}: the guest path {duplicates[0]!r} is used twice")
    startup_hook = _parse_hooks(data.get("hooks"), folder, toml)
    return HarnessDefinition(
        name=name,
        description=description,
        path=folder,
        source=source,
        image_api=image_api,
        install_file=install_file,
        versions=_parse_versions(data.get("versions"), toml),
        commands=_parse_commands(data.get("commands"), toml),
        env=_parse_env(data.get("env"), toml),
        config_mounts=config_mounts,
        config_copies=config_copies,
        skill_mounts=skill_mounts,
        check_command=_parse_check(data.get("check"), toml),
        startup_hook=startup_hook,
        daemons=_parse_harness_daemons(data.get("daemons"), toml),
        data_stores=_parse_harness_data_stores(data.get("data_stores"), toml),
        settings=_parse_settings(data.get("settings"), toml),
    )


@dataclass(frozen=True)
class SelectedHarness:
    """One harness of the selection, with its effective versions.

    :ivar definition: The loaded definition of the harness.
    :ivar versions: Effective versions: the defaults of the
        definition's ``[versions]`` table with the user pins applied.
    """

    definition: HarnessDefinition
    versions: dict[str, str]

    @property
    def name(self) -> str:
        """Return the harness name."""
        return self.definition.name

    def version_env(self) -> dict[str, str]:
        """Return the ``HARNESS_VERSION_*`` variables for the install.

        The environment variable of a version key is ``HARNESS_VERSION_``
        plus the key in upper case with ``-`` replaced by ``_``.

        :returns: Environment variable name -> effective version.
        """
        return {
            f"HARNESS_VERSION_{key.upper().replace('-', '_')}": value
            for key, value in self.versions.items()
        }


@dataclass(frozen=True)
class SelectedHarnesses:
    """The harnesses selected for a project, sorted by name.

    All list methods return entries in harness name order and, inside
    one harness, in definition file order.
    """

    harnesses: tuple[SelectedHarness, ...]

    @property
    def names(self) -> tuple[str, ...]:
        """Return the harness names in selection order."""
        return tuple(selected.name for selected in self.harnesses)

    def is_selected(self, name: str) -> bool:
        """Return whether a harness name is selected.

        :param name: Harness name.
        :returns: ``True`` when the selection holds the harness.
        """
        return any(selected.name == name for selected in self.harnesses)

    def get(self, name: str) -> SelectedHarness | None:
        """Return one selected harness by name.

        :param name: Harness name.
        :returns: The harness, or ``None`` when it is not selected.
        """
        for selected in self.harnesses:
            if selected.name == name:
                return selected
        return None

    def command_owners(self) -> dict[str, str]:
        """Map every command link name to its harness name."""
        owners: dict[str, str] = {}
        for selected in self.harnesses:
            for link in selected.definition.commands:
                owners[link] = selected.name
        return owners

    def env(self) -> dict[str, str]:
        """Merge the ``[env]`` tables of all selected harnesses."""
        env: dict[str, str] = {}
        for selected in self.harnesses:
            env.update(selected.definition.env)
        return env

    def config_mounts(self) -> list[tuple[str, HostMapping]]:
        """Return ``(harness name, mapping)`` for every config mount."""
        return [
            (selected.name, mapping)
            for selected in self.harnesses
            for mapping in selected.definition.config_mounts
        ]

    def config_copies(self) -> list[tuple[str, HostMapping]]:
        """Return ``(harness name, mapping)`` for every config copy."""
        return [
            (selected.name, mapping)
            for selected in self.harnesses
            for mapping in selected.definition.config_copies
        ]

    def skill_mounts(self) -> list[tuple[str, HostMapping]]:
        """Return ``(harness name, mapping)`` for every skill mount."""
        return [
            (selected.name, mapping)
            for selected in self.harnesses
            for mapping in selected.definition.skill_mounts
        ]

    def daemons(self) -> list[tuple[str, DaemonConfig]]:
        """Return ``(harness name, daemon)`` for every harness daemon."""
        return [
            (selected.name, daemon)
            for selected in self.harnesses
            for daemon in selected.definition.daemons
        ]

    def data_stores(self) -> list[tuple[str, DataStoreConfig]]:
        """Return ``(harness name, data store)`` for every harness store."""
        return [
            (selected.name, store)
            for selected in self.harnesses
            for store in selected.definition.data_stores
        ]


def resolve_harness_settings(
    config: HarnessesConfig,
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, list[SettingDefinition]]]:
    """Resolve the values of the selected harness settings.

    Values come from the merged configuration, then the definition
    default. A setting with ``host_env`` takes its value from that host
    environment variable only. An empty string counts as not set in all
    places. Values are returned in plain dictionaries and are never
    stored in the configuration, so a log or a ``repr`` cannot show a
    secret.

    :param config: Parsed ``[harnesses]`` configuration.
    :param harnesses: The selected harnesses.
    :param environ: Host environment mapping for secret values, defaults
        to :data:`os.environ`.
    :returns: Resolved values and missing required settings, both by
        harness name. A harness with no values or no missing settings is
        omitted from the matching mapping.
    """
    env = os.environ if environ is None else environ
    values: dict[str, dict[str, str]] = {}
    missing: dict[str, list[SettingDefinition]] = {}
    for selected in harnesses.harnesses:
        configured = config.settings.get(selected.name, {})
        resolved: dict[str, str] = {}
        missing_required: list[SettingDefinition] = []
        for setting in selected.definition.settings:
            value: str | None = None
            if setting.host_env is not None:
                host_value = env.get(setting.host_env)
                if host_value:
                    value = host_value
            else:
                configured_value = configured.get(setting.name)
                if configured_value:
                    value = configured_value
                elif setting.default:
                    value = setting.default
            if value is not None:
                resolved[setting.name] = value
            elif setting.required:
                missing_required.append(setting)
        if resolved:
            values[selected.name] = resolved
        if missing_required:
            missing[selected.name] = missing_required
    return values, missing


def _check_port_clashes(daemons: list[tuple[str, DaemonConfig]]) -> None:
    """Reject a port that two daemons use when a harness daemon is involved.

    Two project daemons on one port stay legal, because existing projects
    can depend on it.

    :param daemons: ``(source, daemon)`` pairs in merged order; a source
        is ``project`` or ``harness <name>``.
    :raises HarnessError: When two daemons use one port and at least one
        of them is a harness daemon.
    """
    first_by_port: dict[int, tuple[str, str]] = {}
    for source, daemon in daemons:
        if daemon.port is None:
            continue
        first = first_by_port.get(daemon.port)
        if first is None:
            first_by_port[daemon.port] = (source, daemon.name)
            continue
        first_source, first_name = first
        if source == "project" and first_source == "project":
            continue
        raise HarnessError(
            f"Daemon {first_name!r} ({first_source}) and daemon "
            f"{daemon.name!r} ({source}) both use port {daemon.port}"
        )


def _check_data_store_overlaps(stores: list[tuple[str, DataStoreConfig]]) -> None:
    """Reject overlapping data store mount paths when a harness store is involved.

    Two project stores stay legal here, because the project configuration
    parser checks them before the merge.

    :param stores: ``(source, data store)`` pairs in merged order; a source
        is ``project`` or ``harness <name>``.
    :raises HarnessError: When two data stores overlap and at least one of
        them is from a harness.
    """
    checked: list[tuple[str, DataStoreConfig]] = []
    for source, store in stores:
        for earlier_source, earlier in checked:
            if not guest_paths_overlap(earlier.mount_path, store.mount_path):
                continue
            if source == "project" and earlier_source == "project":
                continue
            raise HarnessError(
                f"Data store {earlier.name!r} ({earlier_source}) and data "
                f"store {store.name!r} ({source}) have overlapping mount "
                f"paths: {earlier.mount_path} and {store.mount_path}"
            )
        checked.append((source, store))


def with_harnesses(
    config: AgentCircusConfig, harnesses: SelectedHarnesses
) -> AgentCircusConfig:
    """Merge the harness env, daemons, and data stores into the configuration.

    The harness ``[env]`` tables feed the merged environment of exec,
    hooks, and daemons. A variable that both the project ``[env]`` and a
    harness set keeps the project value. Project daemons come first, then
    harness daemons in harness name order; a project daemon replaces a
    harness daemon with the same name. Project data stores come first, then
    harness data stores in harness name order; a project data store replaces
    a harness store with the same name and cannot cause an overlap.
    Merging the same selection again changes nothing.

    :param config: Resolved agent-circus configuration.
    :param harnesses: The selected harnesses.
    :returns: A copy of *config* with the merged ``env``, ``daemons``, and
        ``data_stores``.
    :raises HarnessError: When a harness daemon uses the port of another
        daemon, or a harness data store overlaps another data store.
    """
    merged: list[tuple[str, DaemonConfig]] = [
        ("project", daemon) for daemon in config.daemons
    ]
    project_names = {daemon.name for daemon in config.daemons}
    for harness, daemon in harnesses.daemons():
        if daemon.name not in project_names:
            merged.append((f"harness {harness}", daemon))
    _check_port_clashes(merged)
    merged_stores: list[tuple[str, DataStoreConfig]] = [
        ("project", store) for store in config.data_stores
    ]
    project_store_names = {store.name for store in config.data_stores}
    for harness, store in harnesses.data_stores():
        if store.name not in project_store_names:
            merged_stores.append((f"harness {harness}", store))
    _check_data_store_overlaps(merged_stores)
    return dataclasses.replace(
        config,
        env={**harnesses.env(), **config.env},
        daemons=tuple(daemon for _source, daemon in merged),
        data_stores=tuple(store for _source, store in merged_stores),
    )


def _check_clashes(selected: tuple[SelectedHarness, ...]) -> None:
    """Fail when two selected harnesses claim the same value.

    Checked over all selected harnesses: command link names, env keys,
    guest paths of all host mapping kinds together, daemon names, and data
    store names.

    :param selected: The selected harnesses, sorted by name.
    :raises HarnessError: When two harnesses define the same command
        link, the same env key, the same guest path, the same daemon name,
        or the same data store name; the message names both harnesses and
        the clashing value.
    """
    command_owners: dict[str, str] = {}
    env_owners: dict[str, str] = {}
    guest_owners: dict[str, str] = {}
    daemon_owners: dict[str, str] = {}
    data_store_owners: dict[str, str] = {}
    for harness_entry in selected:
        name = harness_entry.name
        for link in harness_entry.definition.commands:
            if link in command_owners:
                raise HarnessError(
                    f"Harnesses {command_owners[link]} and {name} both define "
                    f"the command link {link!r}"
                )
            command_owners[link] = name
        for key in harness_entry.definition.env:
            if key in env_owners:
                raise HarnessError(
                    f"Harnesses {env_owners[key]} and {name} both set the "
                    f"environment variable {key!r}"
                )
            env_owners[key] = name
        for mapping in (
            *harness_entry.definition.config_mounts,
            *harness_entry.definition.config_copies,
            *harness_entry.definition.skill_mounts,
        ):
            if mapping.guest in guest_owners:
                raise HarnessError(
                    f"Harnesses {guest_owners[mapping.guest]} and {name} both "
                    f"use the guest path {mapping.guest}"
                )
            guest_owners[mapping.guest] = name
        for daemon in harness_entry.definition.daemons:
            if daemon.name in daemon_owners:
                raise HarnessError(
                    f"Harnesses {daemon_owners[daemon.name]} and {name} both "
                    f"define the daemon {daemon.name!r}"
                )
            daemon_owners[daemon.name] = name
        for store in harness_entry.definition.data_stores:
            if store.name in data_store_owners:
                raise HarnessError(
                    f"Harnesses {data_store_owners[store.name]} and {name} both "
                    f"define the data store {store.name!r}"
                )
            data_store_owners[store.name] = name


def _find_harness_for_config_table(
    name: str,
    table: str,
    workspace: Path,
    environ: Mapping[str, str] | None,
) -> HarnessDefinition:
    """Load the definition named by a ``[harnesses.<name>]`` config table.

    :param name: Harness name.
    :param table: Config table name, ``versions`` or ``settings``, used
        in error messages.
    :param workspace: Workspace directory of the project.
    :param environ: Host environment mapping for the user config lookup.
    :returns: The loaded definition.
    :raises HarnessError: When no location has the name or the found
        definition is invalid.
    """
    try:
        return find_harness(name, workspace, environ)
    except HarnessError as error:
        found = any(
            os.path.lexists(folder / name)
            for _source, folder in harness_locations(workspace, environ)
        )
        if not found:
            raise HarnessError(
                f"harnesses.{name}.{table}: no harness definition named {name!r}"
            ) from None
        raise HarnessError(f"harnesses.{name}.{table}: {error}") from error


def select_harnesses(
    config: HarnessesConfig,
    workspace: Path,
    environ: Mapping[str, str] | None = None,
) -> SelectedHarnesses:
    """Load and check the harnesses of a ``[harnesses]`` config.

    Every enabled harness is loaded, every pin and setting is checked
    against its definition (also for harnesses that are not enabled),
    and the effective versions are built. Setting values for a secret
    are rejected without printing the value. Command links, env keys,
    guest paths, daemon names, and data store names must be unique over
    all selected harnesses.

    :param config: Parsed ``[harnesses]`` table.
    :param workspace: Workspace directory of the project.
    :param environ: Host environment mapping for the user config lookup.
    :returns: The selection, sorted by harness name.
    :raises HarnessError: When an enabled harness has no valid
        definition, a pin or setting names an unknown harness or key, a
        secret has a value in the configuration, or two harnesses clash.
    """
    definitions: dict[str, HarnessDefinition] = {}
    for name in config.enabled:
        try:
            definitions[name] = find_harness(name, workspace, environ)
        except HarnessError as error:
            raise HarnessError(f"harnesses.enabled: {error}") from error
    for name, pins in config.pins.items():
        definition = _find_harness_for_config_table(
            name, "versions", workspace, environ
        )
        unknown = sorted(key for key in pins if key not in definition.versions)
        if unknown:
            known = ", ".join(sorted(definition.versions)) or "none"
            raise HarnessError(
                f"harnesses.{name}.versions.{unknown[0]} is not a version key "
                f"of {name}; known keys: {known}"
            )
    for name, settings in config.settings.items():
        definition = _find_harness_for_config_table(
            name, "settings", workspace, environ
        )
        definitions_by_name = {setting.name: setting for setting in definition.settings}
        unknown = sorted(key for key in settings if key not in definitions_by_name)
        if unknown:
            known = ", ".join(sorted(definitions_by_name)) or "none"
            raise HarnessError(
                f"harnesses.{name}.settings.{unknown[0]} is not a setting of "
                f"{name}; known settings: {known}"
            )
        for key in settings:
            host_env = definitions_by_name[key].host_env
            if host_env is not None:
                raise HarnessError(
                    f"harnesses.{name}.settings.{key} is a secret. Remove it from "
                    f"the configuration file and set the host variable {host_env} "
                    "instead."
                )
    selected = tuple(
        sorted(
            (
                SelectedHarness(
                    definition=definition,
                    versions={
                        **definition.versions,
                        **config.pins.get(definition.name, {}),
                    },
                )
                for definition in definitions.values()
            ),
            key=lambda entry: entry.name,
        )
    )
    _check_clashes(selected)
    return SelectedHarnesses(selected)


def _host_home(environ: Mapping[str, str] | None = None) -> Path:
    """Return the host home folder for config lookups.

    :param environ: Environment mapping for the ``$HOME`` lookup,
        defaults to :data:`os.environ`.
    :returns: The home folder the mappings resolve against.
    """
    env = os.environ if environ is None else environ
    return Path(env.get("HOME", str(Path.home())))


def resolve_agent_config_mounts(
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
    *,
    warn_missing: bool = True,
) -> list[tuple[str, str]]:
    """Return bind mounts for existing agent harness config directories.

    Iterates the config mounts of the selection, keeps every entry whose
    host directory (``$HOME/<dir>``) exists, and logs each missing one at
    debug level. Most users work with one harness only, so a missing
    folder of another harness is not a problem; ``exec`` warns when it
    starts a harness whose folder is missing. Guest paths assume the
    agent-circus image's root user.

    :param harnesses: The selected harnesses.
    :param environ: Environment mapping for the ``$HOME`` lookup,
        defaults to :data:`os.environ`.
    :param warn_missing: Log missing directories at debug level; callers
        that only need the mount list pass ``False``.
    :returns: ``(host directory, guest path)`` pairs in harness name
        order.
    """
    home = _host_home(environ)
    mounts: list[tuple[str, str]] = []
    for harness, mapping in harnesses.config_mounts():
        host_dir = mapping.host_path(home)
        if not host_dir.is_dir():
            if warn_missing:
                logger.debug(
                    "Host config directory %s for %s not found; skipping its "
                    "sandbox mount (the harness starts without host config and "
                    "credentials). Log in inside the guest or create the "
                    "directory, then re-create the sandbox: agent-circus rm -f "
                    "&& agent-circus up.",
                    host_dir,
                    harness,
                )
            continue
        mounts.append((str(host_dir), mapping.guest))
    return mounts


def missing_harness_config_dir(
    command: list[str],
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, Path] | None:
    """Check whether a command starts a harness with a missing config dir.

    Looks at the base name of the command's first word, resolves the
    owning harness through the selection's command links, and checks the
    harness's host config directories from its definition.

    :param command: The command argv that ``exec`` will run.
    :param harnesses: The selected harnesses.
    :param environ: Environment mapping for the ``$HOME`` lookup,
        defaults to :data:`os.environ`.
    :returns: ``(harness, host directory)`` of the first config mount of
        the owning selected harness whose host folder below ``$HOME``
        does not exist, else ``None``.
    """
    if not command:
        return None
    harness = harnesses.command_owners().get(Path(command[0]).name)
    if harness is None:
        return None
    home = _host_home(environ)
    for name, mapping in harnesses.config_mounts():
        if name != harness:
            continue
        host_dir = mapping.host_path(home)
        if not host_dir.is_dir():
            return harness, host_dir
    return None


def resolve_agent_skill_mounts(
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Return read-only bind mounts for existing user skill directories.

    Iterates the skill mounts of the selection, keeps every entry whose
    host directory (``$HOME/<dir>``) exists, and appends ``:ro`` to the
    guest path so agents in the sandbox cannot change skills that also
    run on the host. A missing directory is normal and only logged at
    debug level. Guest paths assume the agent-circus image's root user.

    :param harnesses: The selected harnesses.
    :param environ: Environment mapping for the ``$HOME`` lookup,
        defaults to :data:`os.environ`.
    :returns: ``(host directory, guest path)`` pairs in harness name
        order; each guest path carries the ``:ro`` read-only option.
    """
    home = _host_home(environ)
    mounts: list[tuple[str, str]] = []
    for _harness, mapping in harnesses.skill_mounts():
        host_dir = mapping.host_path(home)
        if not host_dir.is_dir():
            logger.debug(
                "Host skill directory %s not found; skipping its sandbox mount.",
                host_dir,
            )
            continue
        mounts.append((str(host_dir), f"{mapping.guest}:ro"))
    return mounts


def collect_sandbox_mounts(
    config: AgentCircusConfig,
    workspace: Path,
    harnesses: SelectedHarnesses | None,
    *,
    create: bool,
) -> list[tuple[str, str]]:
    """Combine every share a sandbox gets into one mount list.

    This is the authoritative list of what a sandbox exposes: the
    configured workspace and directory shares (see
    :func:`agent_circus.config.effective_mounts`), the harness config
    directory and user skill mounts of the selection, and the system
    skill store. The launch path sends it to ``msb run`` verbatim, and
    the shadow-mask validation resolves masks against it, so a mask
    source inside *any* share is rejected before a sandbox boots, not
    after.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :param harnesses: The selected harnesses; their config directory and
        user skill mounts join the list. ``None`` (a failed selection)
        contributes no harness mounts.
    :param create: Create the system skill store when missing (sandbox
        creation); with ``False`` an absent store contributes no mount.
    :returns: ``(host path, guest spec)`` pairs; a guest spec may carry
        options such as ``:ro``.
    :raises ConfigurationError: If the configured mounts collide.
    """
    mounts = effective_mounts(config, workspace)
    if harnesses is not None:
        mounts += resolve_agent_config_mounts(harnesses)
        mounts += resolve_agent_skill_mounts(harnesses)
    return mounts + resolve_system_skill_mounts(config, create=create)


def agent_config_file_copies(
    harnesses: SelectedHarnesses,
) -> list[tuple[str, str, str]]:
    """Return the host config files copied into the guest one-way.

    :param harnesses: The selected harnesses.
    :returns: ``(harness, path below $HOME, guest path)`` entries in
        harness name order.
    """
    return [
        (harness, mapping.below_home, mapping.guest)
        for harness, mapping in harnesses.config_copies()
    ]
