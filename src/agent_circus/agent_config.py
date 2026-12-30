"""Agent configuration templating for Agent Circus.

Reads each agent's original configuration file, merges in additions
(e.g. MCP servers), writes the result to the state directory, and
generates a Docker Compose override that bind-mounts the merged
files into agent containers.

The user's host files are never modified.
"""

import json
import logging
import tomllib
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import tomli_w

logger = logging.getLogger(__name__)


def _deep_merge_dicts(
    base: dict[str, Any], additions: dict[str, Any]
) -> dict[str, Any]:
    """Recursively merge *additions* into *base*.

    Nested dict values are merged key by key so unrelated entries
    (e.g. the user's own entries under ``mcp.servers``) survive.
    Every other value type from *additions* replaces the base value;
    additions win on conflicts.

    :param base: Base mapping.
    :param additions: Values to merge in.
    :returns: Merged mapping.
    """
    merged = dict(base)
    for key, value in additions.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(merged[key], value)
        else:
            merged[key] = value
    return merged


# ---------------------------------------------------------------------------
# Handler protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class AgentConfigHandler(Protocol):
    """Structural interface for agent-specific configuration handlers."""

    agent_name: str
    """Docker Compose service name (e.g. ``"claude-code"``)."""

    host_config_path: Path
    """Path to the user's original config file on the host."""

    container_config_path: str
    """Absolute path where the config is expected inside the container."""

    output_filename: str
    """Filename for the merged config in the state directory."""

    def read(self) -> dict[str, Any]:
        """Read and deserialize the user's original config.

        Returns an empty dict if the file does not exist.
        """
        ...

    def merge(self, base: dict[str, Any], additions: dict[str, Any]) -> dict[str, Any]:
        """Merge *additions* into *base* config.

        :param base: The user's original (deserialized) config.
        :param additions: Values to merge in (e.g. ``{"mcp_servers": [...]}``)
        :returns: Merged config.
        """
        ...

    def write(self, config: dict[str, Any], output_path: Path) -> None:
        """Serialize *config* and write it to *output_path*."""
        ...


def build_handler(
    handler: AgentConfigHandler,
    additions: dict[str, Any],
    output_dir: Path,
) -> Path:
    """Read → merge → write using the given handler.

    :param handler: Agent config handler to use.
    :param additions: Values to merge into the user's config.
    :param output_dir: Directory to write the merged config to.
    :returns: Path to the written file.
    """
    base = handler.read()
    merged = handler.merge(base, additions)
    output_path = output_dir / handler.output_filename
    handler.write(merged, output_path)
    logger.debug("Built merged config for %s: %s", handler.agent_name, output_path)
    return output_path


# ---------------------------------------------------------------------------
# JSON-based handlers (Claude Code, OpenCode)
# ---------------------------------------------------------------------------


class ClaudeCodeConfigHandler:
    """Handler for Claude Code configuration (JSON)."""

    agent_name = "claude-code"
    container_config_path = "/home/node/.claude/.claude.json"
    output_filename = "claude-code.json"

    def __init__(self) -> None:
        self.host_config_path = Path.home() / ".claude" / ".claude.json"

    def read(self) -> dict[str, Any]:
        if not self.host_config_path.is_file():
            return {}
        with open(self.host_config_path, encoding="utf-8") as f:
            return json.load(f)

    def merge(self, base: dict[str, Any], additions: dict[str, Any]) -> dict[str, Any]:
        merged = base.copy()
        for key, value in additions.items():
            if (
                key in merged
                and isinstance(merged[key], dict)
                and isinstance(value, dict)
            ):
                if key == "projects":
                    # Per-project merge keeps the agent's own state (history,
                    # allowed tools, ...) next to added flags such as trust.
                    merged[key] = _deep_merge_dicts(merged[key], value)
                else:
                    # Dict-level merge (e.g. mcpServers): additions overwrite
                    # conflicts.
                    merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        return merged

    def write(self, config: dict[str, Any], output_path: Path) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
            f.write("\n")


class OpenCodeConfigHandler:
    """Handler for OpenCode configuration (JSON)."""

    agent_name = "opencode"
    container_config_path = "/home/node/.config/opencode/opencode.json"
    output_filename = "opencode.json"

    def __init__(self) -> None:
        self.host_config_path = Path.home() / ".config" / "opencode" / "opencode.json"

    def read(self) -> dict[str, Any]:
        if not self.host_config_path.is_file():
            return {}
        with open(self.host_config_path, encoding="utf-8") as f:
            return json.load(f)

    def merge(self, base: dict[str, Any], additions: dict[str, Any]) -> dict[str, Any]:
        # Deep merge so nested v2 maps (e.g. ``mcp.servers`` or
        # ``providers.<id>``) from the user's config are preserved.
        return _deep_merge_dicts(base, additions)

    def write(self, config: dict[str, Any], output_path: Path) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
            f.write("\n")


# ---------------------------------------------------------------------------
# TOML-based handlers (Codex, Vibe)
# ---------------------------------------------------------------------------


class _TomlConfigHandler:
    """Base handler for TOML-based agent configs (Codex, Vibe)."""

    host_config_path: Path

    def read(self) -> dict[str, Any]:
        if not self.host_config_path.is_file():
            return {}
        with open(self.host_config_path, "rb") as f:
            return tomllib.load(f)

    def merge(self, base: dict[str, Any], additions: dict[str, Any]) -> dict[str, Any]:
        merged = base.copy()
        for key, value in additions.items():
            if (
                key in merged
                and isinstance(merged[key], list)
                and isinstance(value, list)
            ):
                # Array merge by "name" field: additions overwrite entries
                # with the same name, new entries are appended.
                merged[key] = _merge_named_arrays(merged[key], value)
            elif (
                key in merged
                and isinstance(merged[key], dict)
                and isinstance(value, dict)
            ):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        return merged

    def write(self, config: dict[str, Any], output_path: Path) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as f:
            tomli_w.dump(config, f)


class CodexConfigHandler(_TomlConfigHandler):
    """Handler for Codex configuration (TOML)."""

    agent_name = "codex"
    container_config_path = "/home/node/.codex/config.toml"
    output_filename = "codex.toml"

    def __init__(self) -> None:
        self.host_config_path = Path.home() / ".codex" / "config.toml"


class VibeConfigHandler(_TomlConfigHandler):
    """Handler for Mistral Vibe configuration (TOML)."""

    agent_name = "mistral-vibe"
    container_config_path = "/home/node/.vibe/config.toml"
    output_filename = "mistral-vibe.toml"

    def __init__(self) -> None:
        self.host_config_path = Path.home() / ".vibe" / "config.toml"


# ---------------------------------------------------------------------------
# Merge helpers
# ---------------------------------------------------------------------------


def _merge_named_arrays(
    base: list[dict[str, Any]], additions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge two lists of dicts by the ``name`` field.

    Entries in *additions* overwrite base entries with the same name.
    New entries are appended.  Order: base entries first (updated
    in-place), then new additions.

    Falls back to simple concatenation if entries lack ``name`` fields.

    :param base: Original list of entries.
    :param additions: Entries to merge in.
    :returns: Merged list.
    """
    # Check if entries have "name" fields for keyed merging.
    if not all(isinstance(e, dict) and "name" in e for e in [*base, *additions]):
        return [*base, *additions]

    by_name: dict[str, dict[str, Any]] = {e["name"]: e for e in base}
    order: list[str] = [e["name"] for e in base]

    for entry in additions:
        name = entry["name"]
        if name not in by_name:
            order.append(name)
        by_name[name] = entry

    return [by_name[name] for name in order]


# ---------------------------------------------------------------------------
# All handlers
# ---------------------------------------------------------------------------


class PiConfigHandler:
    """Handler for Pi configuration (JSON).

    Pi keeps its settings at ``~/.pi/agent/settings.json`` — one level deeper
    than the other supported agents — so :attr:`store_subpath` tells
    :func:`merge_agent_config_store` to write into the store's ``agent``
    subdirectory instead of its root.
    """

    agent_name = "pi"
    container_config_path = "/home/node/.pi/agent/settings.json"
    output_filename = "pi-settings.json"
    store_subpath = "agent"

    def __init__(self) -> None:
        self.host_config_path = Path.home() / ".pi" / "agent" / "settings.json"

    def read(self) -> dict[str, Any]:
        if not self.host_config_path.is_file():
            return {}
        with open(self.host_config_path, encoding="utf-8") as f:
            return json.load(f)

    def merge(self, base: dict[str, Any], additions: dict[str, Any]) -> dict[str, Any]:
        # Settings are nested (defaultProvider, mcpServers, extensions, ...);
        # deep merge keeps sibling keys that additions do not mention.
        return _deep_merge_dicts(base, additions)

    def write(self, config: dict[str, Any], output_path: Path) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
            f.write("\n")


HANDLERS: list[type[AgentConfigHandler]] = [
    ClaudeCodeConfigHandler,
    CodexConfigHandler,
    VibeConfigHandler,
    OpenCodeConfigHandler,
    PiConfigHandler,
]


# ---------------------------------------------------------------------------
# Compose override generation
# ---------------------------------------------------------------------------


def build_agent_configs_override(
    additions: dict[str, dict[str, Any]],
    output_dir: Path,
    excluded_agents: set[str] | None = None,
) -> str:
    """Build merged agent configs and return a Compose override JSON string.

    For each agent, reads the user's original config, merges in
    *additions*, writes the result to *output_dir*, and produces a
    Compose override that bind-mounts the merged files into the
    corresponding containers.

    :param additions: Per-agent additions dict, keyed by agent name.
        Example::

            {
                "claude-code": {"mcpServers": {...}},
                "codex": {"mcp_servers": [...]},
                "mistral-vibe": {"mcp_servers": [...]},
                "opencode": {"mcp": {...}},
            }

    :param output_dir: Directory to write merged config files to.
    :type output_dir: Path
    :param excluded_agents: Agents whose config is managed through another
        writable mount, such as a project data store.
    :returns: Compose override as a JSON string.
    :rtype: str
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    services: dict[str, Any] = {}
    excluded_agents = excluded_agents or set()

    for handler_cls in HANDLERS:
        handler = handler_cls()
        if handler.agent_name in excluded_agents:
            continue
        agent_additions = additions.get(handler.agent_name, {})
        if not agent_additions:
            continue

        output_path = build_handler(handler, agent_additions, output_dir)
        services[handler.agent_name] = {
            "volumes": [
                f"{output_path}:{handler.container_config_path}",
            ],
        }

    return json.dumps({"services": services})


def merge_agent_config_store(
    agent_name: str,
    additions: dict[str, Any],
    store_dir: Path,
) -> Path:
    """Merge generated additions into an agent config data store.

    :param agent_name: Agent service whose native config should be updated.
    :param additions: Values to merge into the native agent configuration.
    :param store_dir: Host directory mounted at the agent's config directory.
    :returns: Path to the updated native configuration file.
    :raises ValueError: If ``agent_name`` has no configuration handler.
    """
    for handler_cls in HANDLERS:
        handler = handler_cls()
        if handler.agent_name != agent_name:
            continue

        # ``store_subpath`` supports agents whose config lives in a
        # subdirectory of the mounted config directory (Pi: ``agent/``).
        subpath = str(getattr(handler, "store_subpath", ""))
        config_path = store_dir / subpath / Path(handler.container_config_path).name
        handler.host_config_path = config_path
        merged = handler.merge(handler.read(), additions)
        handler.write(merged, config_path)
        return config_path

    raise ValueError(f"Unsupported agent config store: {agent_name}")
