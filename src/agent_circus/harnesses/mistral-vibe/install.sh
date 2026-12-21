#!/bin/sh
# Install Mistral Vibe below $HARNESS_PREFIX. agent-circus runs this
# script as root with sh in a short-lived installer sandbox, in a copy
# of this folder. It passes HARNESS_NAME, HARNESS_PREFIX, HARNESS_ARCH,
# and one HARNESS_VERSION_<KEY> per [versions] key of harness.toml.
set -eu

mkdir -p "$HARNESS_PREFIX"
cp pyproject.toml uv.lock "$HARNESS_PREFIX/"
cd "$HARNESS_PREFIX"

# Pin the target environment: uv would otherwise install into a
# VIRTUAL_ENV inherited from the caller instead of into the prefix.
export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
unset VIRTUAL_ENV

# uv sync installs exactly what the lockfile says. A pinned version or
# "latest" differs from pyproject.toml; then uv add resolves it and
# writes a new lockfile into the prefix. uv uses the Python 3.14 that
# the base image carries (UV_PYTHON), so nothing else is downloaded.
if python3 -c '
    import sys, tomllib
    with open("pyproject.toml", "rb") as stream:
        deps = tomllib.load(stream)["project"]["dependencies"]
    sys.exit(deps != ["mistral-vibe==" + sys.argv[1]])
' "$HARNESS_VERSION_MISTRAL_VIBE"; then
    uv sync --frozen
else
    if [ "$HARNESS_VERSION_MISTRAL_VIBE" = "latest" ]; then
        # uv add keeps the exact pin that pyproject.toml already
        # carries, so "latest" would just reinstall the bundled
        # version. Drop the pin in this copy and ask uv explicitly for
        # a fresh resolution of that one package.
        python3 -c '
            import pathlib
            path = pathlib.Path("pyproject.toml")
            text = path.read_text()
            needle = "mistral-vibe=="
            start = text.index(needle)
            end = text.index(chr(34), start)
            path.write_text(text[:start] + "mistral-vibe" + text[end:])
        '
        uv add mistral-vibe --upgrade-package mistral-vibe
    else
        uv add "mistral-vibe==$HARNESS_VERSION_MISTRAL_VIBE"
    fi
fi

# Record the versions that uv really installed ("latest" becomes a
# version number here).
mkdir -p .harness
.venv/bin/python -c '
    import importlib.metadata
    import json
    print(json.dumps(
        {"mistral-vibe": importlib.metadata.version("mistral-vibe")}, indent=2
    ))
' > .harness/versions.json
