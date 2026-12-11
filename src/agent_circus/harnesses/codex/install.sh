#!/bin/sh
# Install Codex and the codex-acp ACP adapter below $HARNESS_PREFIX.
# agent-circus runs this script as root with sh in a short-lived
# installer sandbox, in a copy of this folder. It passes HARNESS_NAME,
# HARNESS_PREFIX, HARNESS_ARCH, and one HARNESS_VERSION_<KEY> per
# [versions] key of harness.toml.
set -eu

mkdir -p "$HARNESS_PREFIX"
cp package.json package-lock.json "$HARNESS_PREFIX/"
cd "$HARNESS_PREFIX"

set -- \
    "@openai/codex@$HARNESS_VERSION_CODEX" \
    "@agentclientprotocol/codex-acp@$HARNESS_VERSION_CODEX_ACP"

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

# codex-acp can bring its own nested copy of @openai/codex (with a
# platform package of about 436 MB). Replace it with a link to the
# @openai/codex package of this harness. Shortcut: codex-acp then talks
# to a newer codex than it pins. If codex-acp sessions fail, this link
# is the first suspect. When npm already shares one codex copy, there
# is no nested copy, and the link changes nothing.
nested="$m/@agentclientprotocol/codex-acp/node_modules/@openai"
rm -rf "$nested/codex" "$nested"/codex-*
mkdir -p "$nested"
ln -s "$m/@openai/codex" "$nested/codex"
node "$nested/codex/bin/codex.js" --version >/dev/null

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
' codex=@openai/codex codex-acp=@agentclientprotocol/codex-acp
