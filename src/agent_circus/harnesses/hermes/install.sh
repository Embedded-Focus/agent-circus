#!/bin/sh
# Install Hermes Agent with its Webapp below $HARNESS_PREFIX. agent-circus
# runs this script as root with sh in a short-lived installer sandbox, in a
# copy of this folder. It passes HARNESS_NAME, HARNESS_PREFIX, HARNESS_ARCH,
# and HARNESS_VERSION_HERMES.
#
# The steps follow the Dockerfile of Hermes. The result works only at this
# prefix, because the environment and the stamp contain absolute paths.
set -eu

repo=https://github.com/NousResearch/hermes-agent
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

version="$HARNESS_VERSION_HERMES"
if [ "$version" = "latest" ]; then
    # Hermes also has date tags such as v2026.9.24. The limit of three digits
    # skips them.
    version="$(git ls-remote --refs --tags "$repo" 'v*' |
        sed -n 's|.*refs/tags/v\([0-9]\{1,3\}\.[0-9]*\.[0-9]*\)$|\1|p' |
        sort -V | tail -n 1)"
    [ -n "$version" ] || { echo "no release tag found in $repo" >&2; exit 1; }
fi

git init -q "$work/git"
git -C "$work/git" fetch -q --depth 1 "$repo" "refs/tags/v$version:refs/tags/pin"
commit="$(git -C "$work/git" rev-parse 'pin^{commit}')"

# A tag can move. The file "commit" holds the commit that we tested.
read -r known_version known_commit <commit
if [ "$version" != "$known_version" ]; then
    echo "warning: no known commit for Hermes $version; the tag points to $commit" >&2
elif [ "$commit" != "$known_commit" ]; then
    echo "tag v$version points to $commit, expected $known_commit" >&2
    exit 1
fi

# Keep the caches of all tools out of the layer.
export HOME="$work/home" XDG_CACHE_HOME="$work/cache" UV_CACHE_DIR="$work/uv" npm_config_cache="$work/npm"
export HERMES_HOME="$work/hermes-home" PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
# Not "tools": that is a Python package of Hermes.
export HERMES_RUNTIME_DIR="$HARNESS_PREFIX/tool-store"
mkdir -p "$HOME" "$HERMES_HOME" "$HARNESS_PREFIX"

git -C "$work/git" archive --format=tar pin -- . ':(exclude)tests' ':(exclude)website' ':(exclude)evals' ':(exclude)nix' ':(exclude).github' ':(exclude)contributors' | tar -x -C "$HARNESS_PREFIX"
cd "$HARNESS_PREFIX"

python3 -c 'from pm import ensure
for name in ("uv", "python", "node", "npm", "pnpm", "ripgrep"): ensure(name, explicit=True)'
bin() { python3 -c 'import sys; from pm import installed_package; print(installed_package(sys.argv[1]).binary)' "$1"; }
py=$(bin python); node=$(bin node); pnpm=$(bin pnpm)

# The package manager of Hermes needs its own sealed runtime.
"$py" -c 'import sys
from pathlib import Path
from pm import stage_manager_runtime
from scripts.bundles.payload import seal_pm_runtime
root, python = Path.cwd(), Path(sys.executable).resolve()
stage_manager_runtime(python=python, destination=root / "pm-runtime", project=root / "pm")
seal_pm_runtime(root, python)'
# "messaging" has the packages for Telegram, Discord, and Slack. If a package is
# missing at run time, Hermes copies the complete environment into its home.
"$py" -m pm.build_env --source "$PWD" --python "$py" --cache "$work/uv" --out "$PWD/.venv" \
    --no-install-project --sealed --extra web --extra mcp --extra pty --extra uvloop --extra messaging \
    --record-selection

mkdir -p "$work/bin"; ln -s "$pnpm" "$work/bin/pnpm"; ln -s "$node" "$work/bin/node"
# This step needs more than 2 GB of memory. A lower heap limit of Node.js does
# not help, because the bundler is native code.
PATH="$work/bin:$PATH" "$node" apps/desktop/scripts/build-webapp.mjs

# Without "docker" as the distribution, Hermes does not find that runtime.
"$py" scripts/write_install_stamp.py --output install-stamp.json --commit "$commit" \
    --base-version "$version" --distance 0 --source ci --distribution docker --update-mechanism external
.venv/bin/python - <<'P'
import json, sysconfig
from pathlib import Path
from scripts.build.agent import assemble
from scripts.build.inputs import AgentInputs, RESOURCE_ENV
from pm.store import current_target
root = Path.cwd(); env = root / ".venv"
path = root / "install-stamp.json"; stamp = json.loads(path.read_text()); stamp["pmRuntime"] = str(root / "pm-runtime"); path.write_text(json.dumps(stamp) + "\n")
site = Path(sysconfig.get_path("purelib", vars={"base": str(env), "platbase": str(env)}))
print(json.dumps(assemble(AgentInputs(project=root / "pyproject.toml", code=root, repo=".", placement="fixed",
    target=current_target(), python=env / "bin/python", site_packages=site, environment=env, tools=root / "tool-store",
    pm_runtime=root / "pm-runtime", bin_dir="libexec", stamp=path,
    resources={n: root / n for n in RESOURCE_ENV}, frontends={"webapp": root / "apps/desktop/dist-webapp"}), root)["runtime"]))
P

# Keep only the built Webapp of the Node projects.
mv apps/desktop/dist-webapp "$work/dist"
rm -rf .build apps ui-tui web tests-js node_modules docker
mkdir -p apps/desktop && mv "$work/dist" apps/desktop/dist-webapp
# Only the Webapp build needs pnpm, and only native Node builds need the headers.
rm -rf tool-store/pnpm-* tool-store/node-*/include
# Hermes warns at each start about a missing tool of its lock list. ffmpeg has
# 438 MB and serves only voice features, so remove it from the list.
"$py" - <<'P'
import json
from pathlib import Path
path = Path("pm/lock.json")
lock = json.loads(path.read_text())
del lock["packages"]["ffmpeg"]
path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
P
# Without bytecode in the layer, each start of Hermes writes it to the prefix.
# compileall also fails for files that are not meant for this Python version.
"$py" -m compileall -q -j 0 --invalidation-mode unchecked-hash . >/dev/null 2>&1 || true

mkdir -p .harness
printf '{"hermes": "%s"}\n' "$version" >.harness/versions.json
