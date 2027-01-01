# Basics

This page describes the installation options, how agent-circus works, the sandbox image, and the lifecycle of a sandbox.

## Installation Options

### Installing from a Checkout

To install agent-circus from a checkout, run this command in the
repository root:

``` shell
uv tool install .
```

To run agent-circus without installing it, use `uv run` from the
repository root:

``` shell
uv run agent-circus version
```

### Version Information

The `version` command prints the version of agent-circus, the path of the msb
binary, and the msb version. agent-circus talks to the msb runtime through the
Python SDK of the `microsandbox` package. The SDK runs an msb binary, and
agent-circus finds that binary through `MSB_PATH` in the environment, `binary`
in the `[msb]` section of your configuration, the binary bundled in the
`microsandbox` package, or `msb` on your `PATH`, in that order. `MSB_PATH` and
`binary` together must name the same file. When they name different files,
agent-circus stops with an error that names both paths. agent-circus expects
the msb version that matches the installed `microsandbox` package. It logs a
warning when a binary from `MSB_PATH`, the configuration, or `PATH` differs
from that version, because command line flags can change between releases.

To run the msb binary that agent-circus uses, run `agent-circus msb`
followed by the msb arguments, for example `agent-circus msb image ls`.
msb commands use the internal sandbox name `agents-<project>`. See
[Direct Engine Access](#direct-engine-access) for details.
`agent-circus version --msb-path` prints only the path of the binary.

### Installing a Pre-release

Pre-releases are on PyPI too. `uv`, `pip`, and `pipx` do not install
them unless you ask for the exact version, so a normal upgrade keeps you
on the latest stable version. Replace the example version `3.1.0rc1` with
the pre-release that you want:

``` shell
uv tool install agent-circus==3.1.0rc1
uvx agent-circus@3.1.0rc1 version
```

### Installing the Development Version

The development version is the latest state of the `develop` branch. It
has features that are not released yet, and it can be unstable. To
install it, run the install script with the `--develop` option:

``` shell
curl -fsSL https://agent-circus.dev/install.sh | sh -s -- --develop
```

To update the development version, run the same command again. To go back
to the latest stable version, run the script without the option.

### Removing agent-circus

First remove the sandboxes that you do not need any more. List them with
`agent-circus ps --all`, then run `agent-circus rm -f <project>` for each
one. This keeps the data stores and the persistent Docker volume. Add
`--data` and `--volumes` to delete them too.

Then run the install script with the `--uninstall` option:

``` shell
curl -fsSL https://agent-circus.dev/install.sh | sh -s -- --uninstall
```

The script stops if a sandbox still runs. It removes only agent-circus.
It keeps uv, your configuration, the caches, and the remaining sandboxes
with their data, and it shows the folders that are left.

## How It Works

agent-circus manages one project per workspace, and one project maps to
one sandbox. The project name is the public identifier: you type it in
commands such as `agent-circus rm -f <project>`. By default the project
name is the name of your workspace directory, sanitized to lowercase
letters, digits, and hyphens. You can set an explicit name in the
configuration:

``` toml
[project]
name = "personal-learning"
```

An explicit name must already be canonical: lowercase letters, digits,
and hyphens, no leading or trailing hyphen, at most 56 characters. It is
not sanitized; an invalid name is rejected with an error.

The internal sandbox name is `agents-<project>`. Microsandbox uses this
name; you normally never type it. The `agents-` prefix is reserved for
agent-circus, so a name like `agents-stempelwerk` is rejected as a
project name. Two workspaces with the same directory name (for example
two checkouts named `learning`) must set different `[project]` names;
otherwise the second workspace cannot operate on the first workspace's
sandbox. All agent harnesses run in the one sandbox of the project. You
select the harness per command, not per sandbox.

### Direct Engine Access

agent-circus runs each sandbox as a micro-VM (a small virtual machine)
through Microsandbox. `agent-circus msb` runs the msb command line tool
of that engine. Everything after `msb` goes to msb unchanged, so every
msb command works. Use this for tasks that agent-circus has no command
for. For example, you can increase the size of the root disk of a
running sandbox:

``` shell
agent-circus msb modify agents-sensor-tools --root-disk 8G
```

msb addresses a sandbox by its internal name `agents-<project>`, not by
the public project name. For a project named `sensor-tools`, the
internal name is `agents-sensor-tools`. `agent-circus msb list` shows
all micro-VMs on the host with their internal names, also micro-VMs
that other tools run:

``` console
$ agent-circus msb list
NAME                               IMAGE                                  STATUS     CREATED
agents-sensor-tools                localhost/agent-circus:13113d3c5e64    running    2026-12-22 20:42:15
agents-beacon-flash                localhost/agent-circus:ff7e754b4b58    running    2026-12-22 17:46:38
agents-rtos-playground             localhost/agent-circus:13113d3c5e64    running    2026-12-21 23:12:58
```

`agent-circus ps` shows the public project names instead. See
[Lifecycle](#lifecycle) for that table. Use the internal name for every
msb command.

msb changes the sandbox outside of agent-circus. agent-circus records
its own state, and it cannot see or undo these changes. Do not stop,
restart, or remove the sandbox with msb. Use the agent-circus commands
for that. See [Lifecycle](#lifecycle) for the details.

The lifecycle has three steps:

1. agent-circus pulls the published base image into its local cache
   and installs the harness layers (only what is missing).
2. Boot the sandbox from the composed image with `agent-circus up`.
3. Start a harness with `agent-circus exec` whenever you need one.

The first `up` takes about a minute: it pulls the base image and
installs the harnesses. Later boots reuse the cached layers and take
about 2 seconds.

agent-circus boots the sandbox through the Python SDK of the
`microsandbox` package, detached, with the `init` option set. That hands
PID 1 to s6-overlay, the init system in the image. s6 starts and
supervises the services of the image: the SSH agent bridge, the TLS CA
import, and the Docker engine. The services start on every boot,
including `agent-circus start`, and s6 restarts them when they crash. A
boot without the `init` option skips this hand-off. agent-circus never
uses it.

After a boot or a start, agent-circus asks the guest for `docker info` until
the Docker engine answers. If the engine does not answer within the probe
budget, agent-circus prints the last probe error and the path to the guest log.

## Open Protocols

agent-circus is built around open interfaces instead of editor- or
vendor-specific integrations:

<p align="center">
  <img src="../assets/open_protocols.svg" alt="Open protocols map showing ACP and MCP relationships" width="680" />
</p>

- [ACP — Agent Client Protocol](https://agentclientprotocol.com/) connects
  editors and IDEs to coding agents through a shared client protocol.
  The image contains an ACP entry point for every harness (`opencode acp`,
  `pi-acp`, `claude-agent-acp`, `codex-acp`, `vibe-acp`); see
  [Setting up Editors to Work with ACP](agents.md#setting-up-editors-to-work-with-acp).
- [MCP — Model Context Protocol](https://modelcontextprotocol.io/) connects
  agents to tools, services, and contextual data sources. The agents
  reach MCP servers through the sandbox network, or run them inside the
  sandbox, for example as a daemon; see [Networking](networking.md#networking) and
  [Daemon Settings](networking.md#daemon-settings).
- [Agent Skills](https://agentskills.io/) package reusable agent capabilities
  as portable, declarative instructions and resources. agent-circus makes
  project, user, and system skills available in the sandbox; see
  [Skills](agents.md#skills).
- [A2A — Agent2Agent Protocol](https://a2a-protocol.org/) defines a common
  protocol for communication and task handoff between agents. agent-circus
  does not use A2A yet; the map shows where it fits.

## Images

The sandbox image is composed, not built. agent-circus pulls the base
image `ghcr.io/embedded-focus/agent-circus-base` with its own registry
client (no Podman, no Docker), stores its blobs under
`$XDG_CACHE_HOME/agent-circus/oci/blobs`, and records the pull in
`$XDG_STATE_HOME/agent-circus/image-state.json`. The base image holds
the Linux system, the agent-circus services, and the tools; it holds no
agent harness. See [images/base](../images/base/README.md) for its
contents and its versioning.

agent-circus installs each enabled harness with its definition (see
[Harnesses](harnesses.md)) in a short-lived installer sandbox, caches
the result as a layer tar under
`$XDG_CACHE_HOME/agent-circus/layers/`, and composes the base layers
plus the harness layers into the sandbox image. `msb load` imports the
composite image as `localhost/agent-circus:<hash12>`. A changed base
image, a changed definition, or a changed version pin changes the hash,
so the next `up` composes the new image. Existing sandboxes keep their
image until you re-create them; `up` warns about the drift.

The `build` command runs the same preparation without a sandbox. Use it
to warm the caches before a first `up`:

``` shell
agent-circus build
```

`agent-circus image pull` checks the registry for a newer base image by
the `[image] pull` policy (see
[Configuration Reference](configuration.md#configuration-reference))
without composing anything. `agent-circus image prune` removes images
and layers that no sandbox uses; see
[Images and Disk Use](operations.md#images-and-disk-use).

## Lifecycle

All commands work from your project directory and address the project of
that workspace. agent-circus verifies that the project sandbox was
created for the current workspace before it changes anything: a moved
workspace, or a second workspace with the same project name, is reported
as a conflict instead of being adopted. The commands are:

| Command | Effect |
| --- | --- |
| `agent-circus up` | Boot the sandbox, or reuse the running one. |
| `agent-circus ps` | Show project status for this workspace. |
| `agent-circus volumes` | List Microsandbox volumes (persistent docker volumes included). |
| `agent-circus exec ...` | Run a command or an ACP session in the sandbox. |
| `agent-circus stop` | Stop the sandbox. Guest state persists. |
| `agent-circus start` | Start the sandbox again and verify the Docker engine. |
| `agent-circus rm -f <project>` | Remove a project by name, host-wide, from any directory. |
| `agent-circus rm -f` | Remove this workspace's project after an ownership check. |
| `agent-circus destroy` | Remove this workspace's project with a confirmation prompt. |
| `agent-circus doctor` | Check the workspace, configuration, and project health. Read-only. |

`rm` and `destroy` keep the persistent docker volume unless you pass
`--volumes`. They keep data store volumes unless you pass `--data`.
`--data` deletes the data stores of the project and cannot be undone.
See [Data Stores](configuration.md#data-stores).

`up` never replaces an existing sandbox. Guest state survives every `up`.
Your workspace files come from the host and stay on the host, so `rm` and
`destroy` do not touch them. After it composes a new image, agent-circus
removes old composite images that no sandbox uses. `msb image prune`
removes all images that no sandbox uses, also images of other tools.

`ps` prints a `docker compose ps`-style table (`PROJECT`, `CREATED`,
`STATUS`, `PORTS`) with relative creation ages. The `PROJECT` column
shows the public project name. The `PORTS` column shows the persisted
port forwards in `podman ps` style (for example
`127.0.0.1:8000->8000/tcp`), comma-joined, and stays empty when the
sandbox publishes no ports. The table does not show the internal
forward to the router port 7780 that agent-circus adds for the
[Central Proxy](networking.md#central-proxy). `ps --all` lists every valid agent-circus
project on this host. Plain Microsandbox VMs, and prefixed VMs without a
valid project-root mount, are never listed. `ps --running` lists only
running projects.

`agent-circus stop` shuts the sandbox down cleanly: it asks the s6 init
inside the sandbox to stop all services in order, and waits up to
`stop_timeout` seconds (default 45) for msb to report the sandbox as
stopped. Only then does it force the stop. `agent-circus rm -f` and
`agent-circus destroy` stop a running sandbox in the same way before
they remove it. If the clean stop fails or takes too long, they remove
the sandbox by force. **Do not use `msb stop` or
`msb restart` directly** for these sandboxes: msb 0.7.13 waits forever
(status `draining`), because the init is PID 1 and msb does not reach
it. If that happened to you, run
`msb exec agents-<project> -- kill -TERM 1` or
`msb stop --force agents-<project>` (these are Microsandbox diagnostics
with the internal sandbox name).

For scripts, `ps --format json` prints a JSON array per project with
`project` (the public name), `sandbox_name` (the internal msb name),
`workspace` (the recorded host workspace), `status`, `id`, `created_at`,
`updated_at`, and a typed `ports` array (objects of `host`, `host_port`,
`guest_port`, `protocol`, `internal`). `internal` is `true` for the
router forward that the table hides. msb 0.8 reports no sandbox ID and
no update time, so `id` and `updated_at` are `null`. `ps --quiet` prints project names only, one
per line; the output of `ps --all --quiet` feeds `rm -f` without name
translation. Both stay silent when no project matches.
