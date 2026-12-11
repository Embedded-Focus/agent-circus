#!/bin/sh
# Install Pi and the pi-acp ACP adapter below $HARNESS_PREFIX.
# agent-circus runs this script as root with sh in a short-lived
# installer sandbox, in a copy of this folder. It passes HARNESS_NAME,
# HARNESS_PREFIX, HARNESS_ARCH, and one HARNESS_VERSION_<KEY> per
# [versions] key of harness.toml.
set -eu

mkdir -p "$HARNESS_PREFIX"
cp package.json package-lock.json "$HARNESS_PREFIX/"
cd "$HARNESS_PREFIX"

set -- \
    "@earendil-works/pi-coding-agent@$HARNESS_VERSION_PI" \
    "pi-acp@$HARNESS_VERSION_PI_ACP"

# npm ci installs exactly what the lockfile says. A pinned version or
# "latest" differs from package.json; then npm install resolves it and
# writes a new lockfile into the prefix.
if node -e '
    const deps = require("./package.json").dependencies;
    const same = process.argv.slice(1).every((spec) => {
        const at = spec.lastIndexOf("@");
        return deps[spec.slice(0, at)] === spec.slice(at + 1);
    });
    process.exit(same ? 0 : 1);
' "$@"; then
    npm ci --no-fund --no-audit
else
    npm install --no-fund --no-audit --save-exact "$@"
fi

m="$HARNESS_PREFIX/node_modules"

# Record the versions that npm really installed ("latest" becomes a
# version number here).
mkdir -p .harness
node -e '
    const fs = require("fs");
    const versions = {};
    for (const pair of process.argv.slice(1)) {
        const [key, pkg] = pair.split("=");
        versions[key] = require(`./node_modules/${pkg}/package.json`).version;
    }
    fs.writeFileSync(".harness/versions.json", JSON.stringify(versions, null, 2) + "\n");
' pi=@earendil-works/pi-coding-agent pi-acp=pi-acp
