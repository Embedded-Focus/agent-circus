#!/bin/sh
# Write the harness settings into the Hermes home. agent-circus runs this hook
# at each start of the sandbox, before the gateway.
set -eu
umask 077

# /usr/local/bin/hermes is a link to <prefix>/libexec/hermes.
prefix="$(dirname "$(dirname "$(readlink "$(command -v hermes)")")")"
# The model values that this hook wrote last. A user can select another model
# in Hermes, so write the settings again only after they changed.
state="$HERMES_HOME/.agent-circus-model"
key_env=HERMES_CUSTOM_AGENT_CIRCUS_API_KEY
mkdir -p "$HERMES_HOME"

# Hermes installs a missing optional package into a copy of its environment
# below installs/. It prefers that copy to the layer, also after an update, so
# old packages would run with new code. Remove the copy when the packages of the
# layer changed. Hermes installs the optional packages again when it needs them.
packages="$(ls "$prefix"/.venv/lib/python3*/site-packages | sha256sum)"
packages_state="$HERMES_HOME/.agent-circus-packages"
if [ "$(cat "$packages_state" 2>/dev/null)" != "$packages" ]; then
    rm -rf "$HERMES_HOME/installs"
    printf '%s\n' "$packages" >"$packages_state"
fi

# "hermes config set" takes a value only as an argument, which every process
# in the sandbox can read. Hermes itself stores secrets with this function.
if [ -n "${HARNESS_SETTING_MODEL_API_KEY:-}" ]; then
    (cd "$prefix" && .venv/bin/python -c '
import os, sys
from hermes_cli.config import save_env_value
save_env_value(sys.argv[1], os.environ["HARNESS_SETTING_MODEL_API_KEY"])
' "$key_env")
fi

# A stored key counts too. The host variable is optional, so it can be missing
# at a later start.
key=no
if grep -q "^$key_env=" "$HERMES_HOME/.env" 2>/dev/null; then key=yes; fi
wanted="$HARNESS_SETTING_MODEL_BASE_URL
$HARNESS_SETTING_MODEL
key=$key"
if [ "$(cat "$state" 2>/dev/null)" != "$wanted" ]; then
    hermes config set model.provider custom
    hermes config set model.base_url "$HARNESS_SETTING_MODEL_BASE_URL"
    hermes config set model.default "$HARNESS_SETTING_MODEL"
    if [ "$key" = yes ]; then hermes config set model.key_env "$key_env"; fi
    # Last, so that the next start repeats an interrupted run.
    printf '%s\n' "$wanted" >"$state"
fi

# The Webapp accepts chat connections from this one address only.
public_url="${HARNESS_SETTING_PUBLIC_URL:-${HARNESS_DAEMON_URL_HERMES:-}}"
if [ -n "$public_url" ]; then
    hermes config set webapp.public_url "${public_url%/}"
fi

printf '%s\n' "$HARNESS_SETTING_WEBAPP_PASSWORD" |
    hermes webapp password --username admin --password-stdin
