# Harnesses

This page describes harness definitions: what a harness is, how
agent-circus selects and installs them, and how you write your own
definition.

## What a Harness Is

A harness is one agent program and, when needed, its ACP adapter. The
sandbox needs the harness installed before an agent can run in it. A
harness definition is a folder that tells agent-circus how to install
one harness:

- `harness.toml`: the definition file with the name, the default
  versions, and the settings
- `install.sh`: the install script that agent-circus runs in the
  installer sandbox
- npm files when the harness comes from npm: `package.json`,
  `package-lock.json`, and often `.npmrc`

agent-circus runs `install.sh` in a short-lived installer sandbox, tars
the result, and adds the tar to the sandbox image as one layer. The
base image (`ghcr.io/embedded-focus/agent-circus-base`) carries no
harness. This keeps the harness downloads on your machine, which the
licenses of some agents require.

## The Built-in Harnesses

Six definitions ship with agent-circus:

| Harness | What it brings |
| --- | --- |
| `pi` | [Pi](https://pi.dev/) (Earendil Works), the default interactive harness, and the `pi-acp` ACP adapter |
| `opencode` | [OpenCode](https://opencode.ai/) (SST), which has ACP support built in |
| `claude-code` | [Claude Code](https://github.com/anthropics/claude-code) (Anthropic) and the `claude-agent-acp` ACP adapter |
| `codex` | [Codex](https://github.com/openai/codex) (OpenAI) and the `codex-acp` ACP adapter |
| `mistral-vibe` | [Mistral Vibe](https://github.com/mistralai/mistral-vibe) (Mistral AI), which has ACP support built in |
| `hermes` | [Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research), the CLI and Webapp with a persistent home. It is built-in but not a default. Add `hermes` to `[harnesses] enabled` to install it. |

`agent-circus harness list` shows the six with their source, versions,
and layer state.

## Selection and Version Pins

The `[harnesses]` table selects the harnesses and pins their versions.
By default, `pi`, `opencode`, `claude-code`, `codex`, and
`mistral-vibe` are enabled. Hermes Agent is built-in, but it is not a
default, so you must add `hermes` to `enabled` to install it. The keys:

``` toml
[harnesses]
enabled = ["pi", "codex"]        # only these get installed

[harnesses.codex.versions]
codex = "0.176.0"                # pin one version key
codex-acp = "latest"             # or let the install resolve it

[harnesses.installer]            # the installer sandbox
# memory = "4G"                  # default
# cpus = 2                       # default
# root_disk = "16G"              # default; must not be flat:
```

Every other key under `[harnesses]` is a harness name with a
`versions` table. A pin names a version key of the definition and
replaces its default. `latest` is allowed: `install.sh` then resolves
the newest version from npm and records what it installed. A harness
table can also hold a `settings` table; see
[Harness Settings](#harness-settings).

### Get a New Version of an Agent

- **Pin the version.** Set it in `[harnesses.<name>.versions]`, then
  re-create the sandbox. This is the stable choice.
- **Use `latest`.** Set the pin to `"latest"` (or leave the default
  `latest` of a definition), then run
  `agent-circus harness install <name> --refresh`. The install resolves
  the newest version. Then re-create the sandbox.
- A new agent-circus release also brings new default versions for the
  built-in definitions. `up` warns when a sandbox uses an older image;
  re-create it to move to the new versions.

Mounts are fixed at sandbox creation, so a new harness version reaches
a sandbox only when you re-create it:

``` shell
agent-circus rm -f && agent-circus up
```

Your workspace files stay on the host.

## The Definition Folder

agent-circus finds a definition in three locations, in this order, and
the first match wins. It never merges folders and never falls back to
the next location when a found folder is broken.

| Location | Path |
| --- | --- |
| Project | `<workspace>/.agent-circus/harnesses/<name>/` |
| User | `$XDG_CONFIG_HOME/agent-circus/harnesses/<name>/` (default `~/.config/...`) |
| Built-in | ships inside the agent-circus package |

### harness.toml

The loader accepts these top-level keys:

| Key | Required | Meaning |
| --- | --- | --- |
| `name` | yes | Harness name; must match the folder name (lowercase letters, digits, and `-`). |
| `description` | yes | One line for `harness list`. |
| `image_api` | yes | Minimum base-image contract version the harness needs, for example `"1"`. The install fails when the base image is older. |
| `install` | yes | Table with `file`, the install script name (usually `install.sh`). |
| `versions` | no | Version key -> default version. Each key becomes the environment variable `HARNESS_VERSION_<KEY>` (upper case, `-` becomes `_`). |
| `settings` | no | Table of setting definitions keyed by setting name. When the harness is enabled, the user sets their values in the project or user configuration. See [Harness Settings](#harness-settings). |
| `commands` | no | Command link name -> path below the install folder. The installer links each one into `/usr/local/bin` and removes the link after the layer is built. |
| `env` | no | Extra variables for `exec`, hooks, and daemons of this harness. The project `[env]` wins over them. |
| `config_mounts` | no | Array of `host`/`guest` pairs; host folders mounted into the guest read-write at sandbox creation. `~` in `host` means the home directory. |
| `config_copies` | no | Array of `host`/`guest` pairs; host files copied into the guest one-way after every boot or start. |
| `skill_mounts` | no | Array of `host`/`guest` pairs; host skill folders mounted read-only. |
| `check` | no | Table with `command`, a command list that the installer runs after the install. A failure stops the install. |
| `hooks` | no | Table with `startup`; a table form (`script` or `file`) like the project hooks. It runs as `harness-<name>` before the project hooks. The `file` form must name a file in the definition folder. |
| `daemons` | no | Array of tables like the project `[[daemons]]`. When the harness is enabled, agent-circus registers these daemons with the project daemons. See [Daemons in a Harness](#daemons-in-a-harness). |
| `data_stores` | no | Array of tables like the project `[[data_stores]]`. When the harness is enabled, its stores join the project stores. See [Data Stores](configuration.md#data-stores) and [Data Stores in a Harness](#data-stores-in-a-harness). |

The loader rejects unknown keys, so a typing error does not go
unnoticed.

### Daemons in a Harness

A harness definition can declare daemons in `[[daemons]]`. The entries
use the same fields as the project `[[daemons]]` entries. This example
definition declares one web daemon:

``` toml
# .agent-circus/harnesses/myagent/harness.toml
name = "myagent"
description = "MyAgent CLI with a web interface"
image_api = "1"

[install]
file = "install.sh"

[[daemons]]
name = "myagent-web"
command = ["myagent", "serve", "--host", "0.0.0.0", "--port", "4096"]
port = 4096
env_passthrough = ["re:^MYAGENT_.*$"]
```

The clash rules:

- A project daemon with the same name replaces the complete harness
  daemon. Fields do not merge. Add a project entry with the same name
  to change the port or set `autostart = false`.
- Two enabled harnesses must not declare a daemon with the same name.
- A harness daemon must not use the port of another daemon. This rule
  covers project daemons and daemons of other harnesses. Two project
  daemons on one port stay legal.
- A daemon `env_passthrough` entry must be a pattern or a glob. A
  literal variable name fails the definition load. Use `re:^NAME$` or a
  glob such as `NAME_*`.

### Data Stores in a Harness

A harness definition can declare data stores in `[[data_stores]]`. The
entries use the same three required keys and rules as the project
entries (see [Data Stores](configuration.md#data-stores)). This example
definition declares one store:

``` toml
# .agent-circus/harnesses/myagent/harness.toml
name = "myagent"
description = "MyAgent CLI with persistent state"
image_api = "1"

[install]
file = "install.sh"

[[data_stores]]
name = "myagent-home"
mount_path = "/var/lib/myagent"
size = "10G"
```

The clash rules:

- Two enabled harnesses must not declare a data store with the same
  name.
- Store mount paths must not overlap. A mount path is equal, above, or
  below another path.
- A project data store with the same name replaces the complete harness
  store. Add an entry with all three keys to change the size or mount
  path:

``` toml
[[data_stores]]
name = "myagent-home"
mount_path = "/var/lib/myagent"
size = "20G"
```

### Harness Settings

A harness can declare values that the user must set, such as a model
name or a server address. The harness declares each setting in the
`[settings]` table of `harness.toml`. This example definition declares
three settings:

``` toml
# .agent-circus/harnesses/hermes/harness.toml
name = "hermes"
description = "Hermes agent"
image_api = "1"

[install]
file = "install.sh"

[settings.model]
description = "Model name on the server"
required = true

[settings.public_url]
description = "Address that browsers use, for example with Tailscale"

[settings.webapp_password]
description = "Password of the web interface"
host_env = "HERMES_WEBAPP_PASSWORD"
required = true
```

Each setting has these keys:

| Key | Required | Meaning |
| --- | --- | --- |
| `description` | yes | One line of text for error messages and `harness list`. |
| `default` | no | Value when the user sets none. |
| `required` | no | `true` stops a sandbox start when the value is missing. Also allowed with `host_env`. |
| `host_env` | no | Marks a secret. The value comes from this host variable only. |

Setting names use lowercase letters, digits, and `_`. `default` cannot
be combined with `host_env` or with `required = true`.

The user sets the values in `.agent-circus/config.toml` or in the user
configuration. The two files merge key by key, and the project value
wins:

``` toml
[harnesses.hermes.settings]
model = "my-model"
public_url = "https://box.example.ts.net:8443"
```

Do not put a value for a setting with `host_env` in a configuration
file. agent-circus stops the command and names the host variable. Set
the host variable in every shell that starts the sandbox, including
`up`, `start`, and an `exec` that must start the sandbox.

The startup hook `harness-<name>` gets the values in two groups of
variables:

- `HARNESS_SETTING_<NAME>` for each setting that has a value. The name
  is the setting name in upper case. A setting without a value gives
  no variable.
- `HARNESS_DAEMON_URL_<NAME>` for each exposed daemon that the harness
  declares. The name is the daemon name in upper case, with `-`
  replaced by `_`. The value is the proxy URL that `agent-circus urls`
  shows. A daemon without a port or with `expose = false` gives no
  variable, and a project entry with the same name decides the port and
  `expose`.

Only the startup hook of the harness gets these variables. Project
hooks, daemons, `exec`, and the install do not get them.

Changes apply at the next boot. After you change a value, run
`agent-circus stop` and `agent-circus up`. agent-circus does not detect
a change in a running sandbox.

A startup hook must not write a secret to its output. The sandbox keeps
the hook log in `/var/log/agent-circus/harness-<name>.log`, so a printed
secret stays in the sandbox.

### install.sh

agent-circus runs the script as root with `sh` inside the installer
sandbox, in a **copy** of the definition folder. The contract:

- Environment: `HARNESS_NAME`, `HARNESS_PREFIX` (`/opt/harnesses/<name>`),
  `HARNESS_ARCH` (`amd64` or `arm64`), and one `HARNESS_VERSION_<KEY>`
  per `[versions]` key.
- Everything below `$HARNESS_PREFIX` becomes the layer. Files elsewhere
  (for example in `/usr/local/bin`) do not; the installer carries the
  `[commands]` links itself.
- The script must write `.harness/versions.json` below
  `$HARNESS_PREFIX`, with the versions that it really installed
  (`latest` resolved to a number). The installer fails without it.
- The network is not restricted: the installer sandbox uses the
  configured network profile, and npm reaches the registry.
- Exit codes that the installer reports: `10` the script failed, `11`
  no `.harness/versions.json`, `12` a command target does not exist,
  `13` a command link name already exists in the base image, `14` the
  `[check]` command failed.

The npm-based built-ins install with `npm ci` (when the lockfile
matches the pins) or `npm install --save-exact`, then verify with the
recorded versions. `mistral-vibe` installs from PyPI instead: `uv sync`
with the frozen `uv.lock` (or `uv add` for a pin or `latest`), into a
`.venv` below the prefix, and records the installed version the same
way.

### Lockfiles and .npmrc

A `package-lock.json` pins the npm dependency tree of the harness, and
`.npmrc` can carry npm settings such as registry or script permissions.
Both are part of the definition and go into the layer key, so a change
to either builds a new layer. The PyPI-based `mistral-vibe` definition
ships a `pyproject.toml` and a `uv.lock` instead of npm files; they
enter the layer key the same way. The maintainer script
`scripts/update_templates.py` (see
[Operations](operations.md#updating-versions-maintainers)) keeps the
lockfiles in step with the pinned versions.

## Commands

| Command | Effect |
| --- | --- |
| `agent-circus harness list` | Show the known harnesses with source, versions, and layer state. |
| `agent-circus harness install [NAME...]` | Install the missing layers now. Skips layers that are cached. |
| `agent-circus harness install <name> --refresh` | Build the layer again, also when it is cached. |
| `agent-circus harness new <name>` | Create a definition from a small npm template, in the user folder. |
| `agent-circus harness new <name> --from <built-in>` | Copy a built-in definition as the starting point. |
| `agent-circus harness new <name> --project` | Create the definition in the project folder instead of the user folder. |

A `--from` copy keeps the `[commands]` links, `[[daemons]]`,
`config_copies`, and `skill_mounts` of the source. Command links, guest
paths, and daemon names must be unique over all enabled harnesses. A
copied harness daemon must not use the name or port of a source daemon
while both harnesses are enabled. If the source harness stays enabled,
rename the copy's command links, `[check]` command, and daemons. Remove
the config copies and skill mounts from the copy too.

`up`, `exec`, and `build` install missing layers by themselves, so
`harness install` is mainly for preparing, for refreshing `latest`, or
for retrying a failed install.

## Where Layers and Images Live

- Harness layers: `$XDG_CACHE_HOME/agent-circus/layers/<key>.tar`
  (default `~/.cache/...`). The layer key is a hash of the definition
  files, the effective versions, the image-api major, and the CPU
  architecture.
- Base image blobs: `$XDG_CACHE_HOME/agent-circus/oci/blobs`, with the
  state in `$XDG_STATE_HOME/agent-circus/image-state.json`.
- Composite images: loaded into the msb image cache as
  `localhost/agent-circus:<hash12>`.

`agent-circus image prune` removes composite images that no sandbox
uses, harness layers that no kept image needs, and blobs of old bases.
Files changed in the last hour stay. See
[Operations](operations.md#images-and-disk-use).

## Examples

### Pin a Version

``` toml
[harnesses.codex.versions]
codex = "0.176.0"
```

Then `agent-circus rm -f && agent-circus up`. The sandbox comes back
with Codex 0.176.0.

### A Minimal User Harness

This example installs a different npm-based agent. Create the folder
with `agent-circus harness new myagent --project` and fill the two
files:

``` toml
# .agent-circus/harnesses/myagent/harness.toml
name = "myagent"
description = "MyAgent CLI with its ACP adapter"
image_api = "1"

[install]
file = "install.sh"

[versions]
myagent = "2.3.0"
myagent-acp = "0.4.1"

[commands]
myagent = "node_modules/.bin/myagent"
myagent-acp = "node_modules/.bin/myagent-acp"

[check]
command = ["myagent", "--version"]
```

``` shell
# .agent-circus/harnesses/myagent/install.sh
#!/bin/sh
set -eu
mkdir -p "$HARNESS_PREFIX"
cp package.json package-lock.json "$HARNESS_PREFIX/"
cd "$HARNESS_PREFIX"
npm ci --no-fund --no-audit
mkdir -p .harness
printf '{"myagent": "%s", "myagent-acp": "%s"}\n' \
  "$HARNESS_VERSION_MYAGENT" "$HARNESS_VERSION_MYAGENT_ACP" \
  > .harness/versions.json
```

Add the definition folder files (`package.json`, `package-lock.json`)
for the two npm packages, list `myagent` under `[harnesses] enabled`
(the default selection covers only the five default harnesses), then run
`agent-circus up`:

``` toml
[harnesses]
enabled = ["pi", "opencode", "claude-code", "codex", "myagent"]
```
