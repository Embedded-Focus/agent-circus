# Migrating agent-circus

This file holds the upgrade guides. Pick the one for your current
version:

- [From 2.x to 3.0](#from-2x-to-30): the image comes from the registry,
  harnesses install from definitions, and the local build is gone.
- [From 1.x to 2.x](#from-1x-to-2x): the sandboxes move from Docker or
  Podman containers to Microsandbox micro-VMs.

## From 2.x to 3.0

agent-circus 3 no longer builds a sandbox image on your host. It pulls
a published base image, installs the agent harnesses on your machine,
and composes both into the image of each sandbox. This section moves a
2.x project to 3.0. For the background, see
[ARCHITECTURE.md](ARCHITECTURE.md) and
[Harnesses](docs/harnesses.md).

### What Changes for You

- **No Podman or Docker on the host.** agent-circus talks to the
  registry and to msb itself. You can uninstall them.
- **The first `up` takes about a minute.** It pulls the base image and
  installs the five default harnesses. Later boots reuse the cached layers
  and take about 2 seconds, as before.
- **Version updates are yours to make.** 2.x shipped the agent versions
  inside the image. 3.0 installs them from definitions, so you pin a
  version or refresh it (see below).
- **agent-circus talks to the runtime through the Python SDK.** It uses
  the SDK of the `microsandbox` package instead of starting the `msb`
  binary for every call. The `microsandbox` package must be version
  0.8.5 or newer (0.8.x).
- **`MSB_PATH` is honoured ahead of `[msb] binary`.** If you already
  set `MSB_PATH`, agent-circus uses that binary too. When `MSB_PATH`
  and `binary` name different files, agent-circus stops with an error
  that names both paths.

### Removed Config Keys

These `[image]` keys have no effect anymore. A config that sets one
fails at load with an error that names the replacement:

| Removed key | Error text | Replacement |
|---|---|---|
| `tag` | `image.tag was removed in agent-circus 3.0: up now pulls a base image and adds the harnesses itself. Remove the key. See MIGRATING.md.` | none: `up` composes the image itself |
| `dockerfile` | `image.dockerfile was removed in agent-circus 3.0: agent-circus no longer builds images. For extra system packages, use a provision hook, a harness definition, or your own base image in image.base. See MIGRATING.md.` | a `provision` hook, a harness definition, or `[image] base` |
| `platform` | `image.platform was removed in agent-circus 3.0: the platform now comes from the host CPU. Remove the key. See MIGRATING.md.` | none: the platform comes from the host CPU |

### Removed Commands and Options

- `agent-circus import` is gone (Typer reports "No such command").
- The hidden `up --build` / `up -b` is gone ("No such option"); `up`
  always prepares the image itself.
- `build` lost its 2.x options: `--engine`, `--dockerfile`,
  `--platform`, `--context`, `--tag`, `--keep-tar`, and `--force`. The
  command now takes only `--workspace`, `--print-tag`, `--pull`,
  `--yes`, and `--tar-dir`.

### New Configuration and Commands

- `[image] base`: the base image reference (default
  `ghcr.io/embedded-focus/agent-circus-base:1`) and `[image] pull`: the
  pull policy (`missing`, `always`, `never`).
- `[harnesses]` with `enabled`, `[harnesses.<name>.versions]` pins, and
  `[harnesses.installer]`; see
  [Harnesses](docs/harnesses.md#selection-and-version-pins).
- `agent-circus harness list`, `harness install [NAME...] [--refresh]`,
  and `harness new <name>`.
- `agent-circus image pull` and `agent-circus image prune
  [--dry-run] [--legacy]`.

### Data Stores

Data stores need agent-circus 3.1 or later. They are back as named disk
volumes. 1.x `[[data_stores]]` entries persisted host folders under
`~/.local/state/agent-circus/<project>/data/`. 3.1 stores data in an msb
named disk volume and requires a `name`, a `mount_path`, and a `size` in
each entry:

``` toml
[[data_stores]]
name = "hermes-home"
mount_path = "/var/lib/hermes"
size = "10G"
```

The stores differ from 1.x in these ways:

- The host cannot see the files directly. The data lives in the msb
  volume. Use `agent-circus exec` and `tar` to make a backup on the host.
- The size cannot change after the first boot. To use a larger store,
  create a new store and restore a backup into it.
- One running sandbox can use a store at a time.
- Harness definitions can declare stores too. A project store with the
  same name replaces the harness store.

agent-circus does not import the old 1.x host folders. Copy the old data
into a new store with `agent-circus exec` if you need it. See
[Data Stores](docs/configuration.md#data-stores).

### Get a New Agent Version

Pin the version in the configuration:

``` toml
[harnesses.codex.versions]
codex = "0.176.0"
```

Or use `latest` and refresh the layer:

``` shell
agent-circus harness install codex --refresh
```

Then re-create the sandbox (`agent-circus rm -f && agent-circus up`).
A new agent-circus release also brings new default versions.

### Doctor Check IDs

Scripts that read `agent-circus doctor --format json` must follow these
renames:

| 2.x check | 3.0 check |
|---|---|
| `msb.image` | `image.composite` |
| – | `image.base` (new) |
| – | `harness.definitions` (new) |
| – | `msb.runtime` (new) |

### Root Disks and Docker

`[msb.sandbox] root_disk = "flat:..."` is rejected at config load: msb
cannot boot an image that agent-circus loads with `msb load` from a
flat root. Use a plain size such as `root_disk = "16G"` for more root
space, and `docker_disk = "10G"` for Docker in the sandbox (see
[Docker and Disks](docs/configuration.md#docker-and-disks)).

### Move Your Sandboxes

An existing sandbox keeps its 2.x image and keeps working. To move it
to the 3.0 image, re-create it:

``` shell
agent-circus rm -f && agent-circus up
```

The workspace files stay on the host. Do this once no work is running
in the sandbox.

If the project sets `[project] name` and `docker_disk_persist = true`,
and an agent-circus version before 2.1.2 created the sandbox, the new
sandbox starts with an empty docker volume. `up` prints a warning that
names the old volume. See
[Docker and Disks](docs/configuration.md#docker-and-disks).

After the last 2.x sandbox is gone, remove the old 2.x images:

``` shell
agent-circus image prune --legacy
```

### Two Examples

A version pin (see above) moves one harness to a fixed version.

A minimal user harness definition installs another npm-based agent; the
full walk-through is in
[Harnesses](docs/harnesses.md#a-minimal-user-harness):

``` toml
# .agent-circus/harnesses/myagent/harness.toml
name = "myagent"
description = "MyAgent CLI with its ACP adapter"
image_api = "1"

[install]
file = "install.sh"

[versions]
myagent = "2.3.0"

[commands]
myagent = "node_modules/.bin/myagent"

[check]
command = ["myagent", "--version"]
```

Create the folder with `agent-circus harness new myagent --project`,
add the `package.json` and `package-lock.json` of the npm package, and
list `myagent` under `[harnesses] enabled` (see
[Harnesses](docs/harnesses.md#a-minimal-user-harness)).

### Staying on 2.x

Pin the major version to keep 2.x:

``` shell
uv tool install 'agent-circus<3'
```

To run 2.x once without installing it:

``` shell
uvx --from 'agent-circus<3' agent-circus version
```

2.x gets fixes on the `v2` branch. uv installs one version of a package
as a tool, so 2.x and 3.x cannot be installed as tools at the same
time.

## From 1.x to 2.x

This section describes the upgrade to 2.x. Its image advice is valid
for 2.x only: agent-circus 3 does not build images (see
[From 2.x to 3.0](#from-2x-to-30)).

agent-circus 2 runs agents in [Microsandbox](https://microsandbox.dev/)
micro-VMs instead of Docker or Podman containers. This guide moves a 1.x
project to 2.x. For the background, see the
[`v1` branch](https://github.com/Embedded-Focus/agent-circus/tree/v1)
and [ARCHITECTURE.md](ARCHITECTURE.md).

### Requirements

- A Linux host with KVM (`ls /dev/kvm` must show the device). msb needs
  KVM; agent-circus does not use it directly.
- Docker or Podman on the host only builds the sandbox image. It never
  runs agent workloads.
- No separate msb installation: the `microsandbox` Python package
  bundles the `msb` binary.

### Before the Upgrade

Remove the 1.x containers while 1.x is still installed:

``` shell
agent-circus rm
```

2.x manages sandboxes through msb, not through Docker Compose. It does
not see or remove the 1.x containers.

### Config Keys

1.x read a `.agent-circus/config.toml` file. 2.x reads the same file,
but only supports a subset of the keys. Unsupported 1.x keys produce a
warning and no effect; unknown or misplaced keys stop the command with
an error.

#### Where Settings Live in 2.x

2.x reads these tables from `.agent-circus/config.toml`:

- `[msb]` with `binary`, and the sub-tables `[msb.sandbox]`,
  `[msb.network]`, `[msb.mounts]` (settings that map directly to the
  msb binary);
- the top-level tables `[image]`, `[agent]`, `[tracing]`, `[skills]`,
  `[[daemons]]`, `[hooks]`, `[env]`, `[logging]`, `[git]`, `[ssh]`,
  `[hosts]`, plus `env_passthrough`, `shadow`, `[[additional_dirs]]` and
  `[[port_forwards]]`.

The stricter rules:

- Unknown or misplaced keys now **fail the command** (they were warned
  about or ignored before).
- Under `[msb]`, only `binary`, `sandbox`, `network`, `mounts` are
  allowed.
- Unknown keys inside any table (`[image]`, `[git]`, `[ssh]`, ...) fail.
- `[skills]` may only be set in the user config
  (`~/.config/agent-circus/config.toml`), not in the project config.
- The user config and the project config merge key by key: tables
  merge recursively and the project value wins; arrays (for example
  `[[daemons]]` or `env_passthrough`) are replaced as a whole by the
  project value.

#### Keys From 1.x

| 1.x key | 2.x replacement |
|---|---|
| `[hooks]` | `[hooks]` (see below) |
| `[ca_certs]` | `[msb.network] trust_host_cas = true` (see below) |
| `[env]` | `[env]` still works, but the behavior changes (see below) |
| `shadow = [...]` | `shadow = [...]` works again (see below) |

#### `shadow` in 2.x

1.x covered each `shadow` path with a read-only `/dev/null` bind mount
in every service. 2.x covers each path with an empty, read-only file
mount in the sandbox. The path must be relative to the project root,
and the file must already exist below the project root. The mask
follows the same host file through every mount that exposes it,
including the git worktree mirror and a custom mount of a workspace
subdirectory.

This protects against ordinary reads in the guest. An agent that can
change mounts in the guest, or that reads a copy or a hard link of the
file, can still get the original bytes. Keep real secrets out of the
workspace when that matters; `env_passthrough` passes them per command.

Mounts are fixed when the sandbox is created. After you change the
`shadow` list, remove and re-create the sandbox
(`agent-circus rm -f && agent-circus up`). `agent-circus doctor`
reports the difference in the `sandbox.shadow` check.

#### `[hooks]` in 2.x

2.x also reads hooks from a top-level `[hooks]` table. It knows the
`provision` and `startup` hooks. The 1.x image-build hook names
`base_root` and `base_user` raise an error; agent-circus 2 has no
image build to run them in. 1.x hook scripts often assume the `node`
user and the 1.x image. Both are gone in 2.x: sandboxes run as root.

- 1.x `base_root` and `base_user` become `[hooks]` `provision`. It
  runs once at sandbox creation, not at image build. Everything runs
  as root, so `/home/node/...` paths become `/usr/local/bin` or
  `/root/...`.
- 1.x `startup` stays `[hooks]` `startup`.
- Hook files in `.agent-circus/hooks/` can stay where they are. Point
  `file` at them.
- For real image-level customization, use a custom `[image] dockerfile`
  based on the bundled `Dockerfile.msb-agents`.

See [Hooks](docs/configuration.md#hooks) in the documentation.

#### `[ca_certs]` to `[msb.network] trust_host_cas`

1.x selected host CA certificate files by filename pattern and
installed them in the container. 2.x cannot select single
certificates. Instead, it copies every CA that the host trusts into the
sandbox:

``` toml
[msb.network]
trust_host_cas = true
```

On Debian or Ubuntu hosts, put certificate files into
`/usr/local/share/ca-certificates/` and run `sudo update-ca-certificates`
on the host first. The option applies only when the sandbox is created;
re-create the sandbox after changing it
(`agent-circus rm -f && agent-circus up`). See
[CA Certificates](docs/networking.md#ca-certificates) in the documentation.

#### `[env]` is applied when commands run

1.x wrote `[env]` into the image at build time, as `ENV` lines. 2.x does
not change the image; it passes the variables when it runs a command
(`exec`, hooks, daemons). A value such as
`PATH = "$PATH:/home/node/.local/bin"` appends to the sandbox's own
`PATH` at command time. A service of the image keeps the value that it
had when the sandbox was created; re-create the sandbox to change such
a value.

### Keys Without a Replacement

These 1.x keys have no 2.x equivalent. agent-circus 2 logs a warning
for them and ignores them.

- `[[mcp_servers]]`: MCP servers ran as sidecar containers, and 1.x
  injected the server URLs into every agent's configuration. 2.x runs
  one sandbox per workspace and has no sidecar concept. Run an MCP
  server inside the sandbox yourself, for example as a daemon under
  `[[daemons]]`.
- `[llama_cpp]`: ran a llama.cpp server as a sidecar for OpenCode. Run
  the server inside the sandbox instead (for example as a daemon).
- `[claude_mem]`: installed Claude-Mem in the image. Install it in the
  sandbox (for example in a `provision` hook).
- `[[data_stores]]`: persisted per-project directories under
  `~/.local/state/agent-circus/<project>/data/`. 2.x kept all state in
  the sandbox and its disks. 3.1 brings data stores back as named disk
  volumes with a new format (see
  [From 2.x to 3.0](#from-2x-to-30)). agent-circus does not import the
  old host folders.
- `[host_credentials]`: mounted an agent's host authentication file
  read-write. 2.x bind-mounts the host config directories of Claude
  Code and Codex into the sandbox directly (see
  [Running Agents](docs/agents.md#running-agents)).
- Deploy mode (`agent-circus init --deploy`): copied templates into
  `.agent-circus/` for per-project customization. 2.x has no deploy
  mode; the image is built from the bundled
  `Dockerfile.msb-agents`. 2.x ignores a leftover
  `.agent-circus/compose.yaml` and logs a warning.

### Commands That 2.x Does Not Have

- `init`: wrote a starter config and (with `--deploy`) deployed
  templates. Write `.agent-circus/config.toml` by hand; see the
  [Configuration Reference](docs/configuration.md#configuration-reference).
- `completion`: installed shell completions. Not needed anymore.
- `config`: managed a key/value config store. 2.x reads plain
  `config.toml` files.
- `deps`: pinned and updated container dependency snapshots. 2.x pins
  the agent harness versions in the image. A new agent-circus release
  brings new versions. To use them, rebuild the image with
  `agent-circus build --force`.

### Staying on 1.x

Pin the major version to keep 1.x:

``` shell
uv tool install 'agent-circus<2'
```

To run 1.x once without installing it:

``` shell
uvx --from 'agent-circus<2' agent-circus version
```

uv installs one version of a package as a tool, so 1.x and 2.x cannot
be installed as tools at the same time.
