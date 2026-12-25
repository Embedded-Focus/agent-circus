"""Creation of new harness definition folders (``harness new``)."""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

from agent_circus.config import HARNESS_NAME_PATTERN, RESERVED_HARNESS_NAMES
from agent_circus.exceptions import HarnessError
from agent_circus.harness import (
    BUILTIN_HARNESS_DIR,
    HarnessSource,
    load_harness_definition,
)

logger = logging.getLogger(__name__)

#: Template of ``harness.toml`` for a new definition.
_HARNESS_TOML_TEMPLATE = """\
# A harness definition. agent-circus runs install.sh in a short-lived
# installer sandbox and adds the result to the sandbox image as one
# layer.
name = "<name>"
description = "Describe the harness in one line"
image_api = "1"

[install]
file = "install.sh"

# Default versions. install.sh gets each one as HARNESS_VERSION_<KEY>,
# for example HARNESS_VERSION_EXAMPLE_CLI. Users can pin other versions
# in [harnesses.<name>.versions] of their config.
[versions]
example-cli = "latest"

# Links in /usr/local/bin. Each target is a path below the install
# folder ($HARNESS_PREFIX).
[commands]
example-cli = "node_modules/.bin/example-cli"

# The installer runs this command after install.sh. A failure stops
# the install.
[check]
command = ["example-cli", "--version"]
"""

#: Template of ``install.sh`` for a new definition.
_INSTALL_SH_TEMPLATE = """\
#!/bin/sh
# Install the harness below $HARNESS_PREFIX. agent-circus runs this
# script as root with sh, in a copy of the definition folder. Only
# files below $HARNESS_PREFIX go into the layer.
set -eu

cd "$HARNESS_PREFIX"
npm init -y >/dev/null
npm install --no-fund --no-audit --save-exact \\
    "example-cli@$HARNESS_VERSION_EXAMPLE_CLI"

# Record the versions that npm really installed ("latest" becomes a
# version number here).
mkdir -p .harness
node -e '
    const version = require("./node_modules/example-cli/package.json").version;
    const versions = { "example-cli": version };
    require("fs").writeFileSync(
        ".harness/versions.json", JSON.stringify(versions, null, 2) + "\\n");
'
"""

_NAME_LINE = re.compile(r'^name = "[^"]*"$', re.MULTILINE)


def create_harness_definition(
    name: str,
    target_root: Path,
    *,
    from_builtin: str | None = None,
    source: HarnessSource = HarnessSource.USER,
) -> Path:
    """Create a new harness definition folder.

    With ``from_builtin``, the named built-in definition is copied and
    its ``name`` line is replaced. Without it, a small npm template is
    written. The new folder must load as a definition; otherwise the
    folder is removed again and the error is raised.

    :param name: New harness name (must be valid and not reserved).
    :param target_root: Folder that receives ``<name>/``; it is created
        when missing.
    :param from_builtin: Name of the built-in definition to copy, or
        ``None`` for the template.
    :param source: Source the new folder belongs to (only used to load
        and check it).
    :returns: The new definition folder.
    :raises HarnessError: When the name is invalid or reserved, the
        target exists, the built-in definition is unknown, or the new
        folder does not load.
    """
    if not HARNESS_NAME_PATTERN.fullmatch(name) or name in RESERVED_HARNESS_NAMES:
        raise HarnessError(f"{name!r} is not a valid harness name or is reserved")
    target_root.mkdir(parents=True, exist_ok=True)
    target = target_root / name
    if target.exists() or target.is_symlink():
        raise HarnessError(f"{target} already exists.")
    try:
        if from_builtin is not None:
            builtin_target = BUILTIN_HARNESS_DIR / from_builtin
            if not builtin_target.is_dir():
                builtins = sorted(
                    entry.name
                    for entry in BUILTIN_HARNESS_DIR.iterdir()
                    if entry.is_dir()
                )
                raise HarnessError(
                    f"No built-in harness named {from_builtin!r}; "
                    f"available: {', '.join(builtins)}"
                )
            shutil.copytree(builtin_target, target)
            toml = target / "harness.toml"
            new_text, count = _NAME_LINE.subn(
                f'name = "{name}"', toml.read_text(), count=1
            )
            if count == 0:
                raise HarnessError(
                    f"The built-in harness {from_builtin} has no name line in "
                    "harness.toml."
                )
            toml.write_text(new_text)
        else:
            target.mkdir()
            (target / "harness.toml").write_text(
                _HARNESS_TOML_TEMPLATE.replace("<name>", name)
            )
            install_sh = target / "install.sh"
            install_sh.write_text(_INSTALL_SH_TEMPLATE)
            install_sh.chmod(0o755)
        load_harness_definition(target, source)
    except HarnessError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    except OSError as error:
        shutil.rmtree(target, ignore_errors=True)
        raise HarnessError(
            f"Cannot create the harness definition {target}: {error}"
        ) from error
    return target
