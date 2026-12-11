"""Staging of harness definitions and the guest install script."""

from __future__ import annotations

import logging
import shlex
import shutil
from pathlib import Path

from agent_circus.harness import HarnessDefinition, SelectedHarness

logger = logging.getLogger(__name__)

#: Name of the installer sandbox.
INSTALLER_SANDBOX_NAME = "circus-harness-installer"
#: Guest folder that holds the read-only definition copies.
GUEST_INPUT_DIR = "/harness-input"
#: Guest folder that receives the layer files.
GUEST_OUTPUT_DIR = "/harness-output"
#: Guest folder that holds one prefix per harness.
GUEST_PREFIX_ROOT = "/opt/harnesses"
#: Guest folder that holds the copies of the definitions during install.
GUEST_SOURCE_ROOT = "/opt/harness-src"
#: Guest folder of the generated command links.
GUEST_BIN_DIR = "/usr/local/bin"
#: Timeout of one harness install in seconds.
INSTALL_TIMEOUT_SECONDS = 1800

#: Exit codes the guest script uses to name the failed step.
EXIT_INSTALL_FAILED = 10
EXIT_NO_VERSIONS_FILE = 11
EXIT_COMMAND_TARGET_MISSING = 12
EXIT_COMMAND_CLASH = 13
EXIT_CHECK_FAILED = 14


def stage_definition(definition: HarnessDefinition, staging_dir: Path) -> Path:
    """Copy one definition folder into the staging folder.

    :param definition: Definition to copy.
    :param staging_dir: Folder that receives ``<name>/``; it must not
        hold that folder yet.
    :returns: The staged folder.
    :raises FileExistsError: When the target already exists.
    """
    target = staging_dir / definition.name
    shutil.copytree(definition.path, target)
    return target


def build_install_script(harness: SelectedHarness, key: str, arch: str) -> str:
    """Build the guest script that installs one harness and tars its layer.

    The script is pure text: the host runs it with
    ``msb exec ... -- sh -c <script>``. Every variable part is quoted.
    The script installs into the prefix, checks the harness, makes the
    command links, tars the layer into the output folder, and removes
    the prefix, the source copy, and the links afterwards, so the next
    harness starts clean and disk space is freed.

    :param harness: The harness to install, with its effective versions.
    :param key: Layer key; names the output files.
    :param arch: CPU architecture, passed as ``HARNESS_ARCH``.
    :returns: The script text.
    """
    definition = harness.definition
    name = shlex.quote(definition.name)
    quoted_key = shlex.quote(key)
    prefix = f"{GUEST_PREFIX_ROOT}/{definition.name}"
    source = f"{GUEST_SOURCE_ROOT}/{definition.name}"
    lines = [
        "set -eu",
        f"n={name}; key={quoted_key}",
        f"p={shlex.quote(prefix)}; src={shlex.quote(source)}",
        f'out={shlex.quote(GUEST_OUTPUT_DIR)}; log="$out/$key.log"',
        'rm -rf "$src" "$p"',
        f'mkdir -p {shlex.quote(GUEST_SOURCE_ROOT)} "$p"',
        f'cp -R {shlex.quote(f"{GUEST_INPUT_DIR}/{definition.name}")} "$src"',
        ': > "$log"',
        'cd "$src"',
    ]
    env_parts = [
        'HARNESS_NAME="$n"',
        'HARNESS_PREFIX="$p"',
        f"HARNESS_ARCH={shlex.quote(arch)}",
    ]
    for key_name, value in sorted(harness.version_env().items()):
        env_parts.append(f"{key_name}={shlex.quote(value)}")
    lines.append(f"env {' '.join(env_parts)} sh {shlex.quote(definition.install_file)}")
    lines[-1] += ' >>"$log" 2>&1 || exit 10'
    lines.extend(
        (
            '[ -f "$p/.harness/versions.json" ] || exit 11',
            'cp "$p/.harness/versions.json" "$out/$key.versions.json"',
        )
    )
    links = sorted(definition.commands.items())
    # Check every link before the first one is made, so a clash leaves
    # no partial set of links behind.
    for link, target in links:
        quoted_target = shlex.quote(f"{prefix}/{target}")
        quoted_link = shlex.quote(f"{GUEST_BIN_DIR}/{link}")
        lines.extend(
            (
                (
                    f'[ -e "$p/{target}" ] || {{ echo "command {link}: {quoted_target} '
                    'does not exist" >>"$log"; exit 12; }'
                ),
                f"if [ -e {quoted_link} ] || [ -L {quoted_link} ]; then",
                (
                    f'    echo "command {link}: {quoted_link} exists in the base '
                    'image" >>"$log"; exit 13'
                ),
                "fi",
            )
        )
    for link, target in links:
        quoted_target = shlex.quote(f"{prefix}/{target}")
        quoted_link = shlex.quote(f"{GUEST_BIN_DIR}/{link}")
        lines.append(f"ln -s {quoted_target} {quoted_link}")
    if definition.check_command is not None:
        check_parts = [
            f"{name_}={shlex.quote(value)}"
            for name_, value in sorted(definition.env.items())
        ]
        check_parts += [shlex.quote(word) for word in definition.check_command]
        lines.append(f'env {" ".join(check_parts)} >>"$log" 2>&1 || exit 14')
    lines.append("cd /")
    tar_entries = [f"{GUEST_PREFIX_ROOT}/{definition.name}".removeprefix("/")]
    tar_entries += [f"{GUEST_BIN_DIR}/{link}".removeprefix("/") for link, _ in links]
    entries_quoted = " ".join(shlex.quote(entry) for entry in tar_entries)
    lines.extend(
        (
            (
                "tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner "
                f'-cf "$out/$key.tar.part" {entries_quoted}'
            ),
            'mv "$out/$key.tar.part" "$out/$key.tar"',
        )
    )
    if links:
        removals = " ".join(shlex.quote(f"{GUEST_BIN_DIR}/{link}") for link, _ in links)
        lines.append(f"rm -f {removals}")
    lines.append('rm -rf "$p" "$src"')
    return "\n".join(lines) + "\n"


def describe_exit_code(code: int) -> str:
    """Return a short text for an exit code of the guest script.

    :param code: Exit code of the ``msb exec`` call.
    :returns: A text that names the failed step.
    """
    return {
        EXIT_INSTALL_FAILED: "install.sh failed",
        EXIT_NO_VERSIONS_FILE: "install.sh did not write .harness/versions.json",
        EXIT_COMMAND_TARGET_MISSING: "a command target does not exist",
        EXIT_COMMAND_CLASH: "a command link exists in the base image",
        EXIT_CHECK_FAILED: "the check command failed",
    }.get(code, f"the installer step failed with exit code {code}")
