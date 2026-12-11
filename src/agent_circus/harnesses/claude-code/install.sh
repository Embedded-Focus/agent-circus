#!/bin/sh
# Install Claude Code and the claude-agent-acp ACP adapter below
# $HARNESS_PREFIX. agent-circus runs this script as root with sh in a
# short-lived installer sandbox, in a copy of this folder. It passes
# HARNESS_NAME, HARNESS_PREFIX, HARNESS_ARCH, and one HARNESS_VERSION_<KEY>
# per [versions] key of harness.toml.
set -eu

mkdir -p "$HARNESS_PREFIX"
cp package.json package-lock.json .npmrc "$HARNESS_PREFIX/"
cd "$HARNESS_PREFIX"

set -- \
    "@anthropic-ai/claude-code@$HARNESS_VERSION_CLAUDE_CODE" \
    "@agentclientprotocol/claude-agent-acp@$HARNESS_VERSION_CLAUDE_AGENT_ACP"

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

# claude-agent-acp brings the Claude Agent SDK. Each of its platform
# packages holds a full claude binary (about 335 MB). Replace each one
# with a link to the claude binary of claude-code. The adapter still
# finds the CLI in the SDK package, so MCP server config keeps going
# over stdin. The SDK names the claude-code version it was built
# against (claudeCodeVersion); stop when the installed claude-code is
# older.
sdk="$m/@agentclientprotocol/claude-agent-acp/node_modules/@anthropic-ai"
[ -d "$sdk/claude-agent-sdk" ] || sdk="$m/@anthropic-ai"
node -e '
    const [sdk, cli] = process.argv.slice(1).map((p) => require(p));
    const parts = (v) => v.split(".").map(Number);
    const [h, w] = [parts(cli.version), parts(sdk.claudeCodeVersion)];
    if ((h[0] - w[0] || h[1] - w[1] || h[2] - w[2]) < 0) {
        console.error(`claude-code ${cli.version} is older than ${sdk.claudeCodeVersion}, which claude-agent-sdk expects`);
        process.exit(1);
    }
' "$sdk/claude-agent-sdk/package.json" "$m/@anthropic-ai/claude-code/package.json"
replaced=0
for d in "$sdk"/claude-agent-sdk-linux-*; do
    [ -d "$d" ] || continue
    ln -sf "$m/@anthropic-ai/claude-code/bin/claude.exe" "$d/claude"
    "$d/claude" --version >/dev/null
    replaced=$((replaced + 1))
done
if [ "$replaced" -eq 0 ]; then
    echo "No claude-agent-sdk platform package below $sdk; the package layout changed." >&2
    exit 1
fi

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
' claude-code=@anthropic-ai/claude-code claude-agent-acp=@agentclientprotocol/claude-agent-acp
