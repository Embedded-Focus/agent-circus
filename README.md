<div align="center">

<img src="https://raw.githubusercontent.com/Embedded-Focus/agent-circus/main/assets/agent_circus_logo.png" alt="AI Agents Circus" width="260">

# AI Agents Circus

*Run AI coding agents in isolated Docker or Podman containers with one config language.*

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/Embedded-Focus/agent-circus/blob/main/LICENSE)
[![CI](https://github.com/Embedded-Focus/agent-circus/actions/workflows/ci.yml/badge.svg)](https://github.com/Embedded-Focus/agent-circus/actions/workflows/ci.yml)
[![Security](https://github.com/Embedded-Focus/agent-circus/actions/workflows/security.yml/badge.svg)](https://github.com/Embedded-Focus/agent-circus/actions/workflows/security.yml)
[![Dependabot](https://img.shields.io/badge/dependabot-enabled-025e8c?logo=dependabot)](https://github.com/Embedded-Focus/agent-circus/security/dependabot)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Docker](https://img.shields.io/badge/runtime-Docker-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![Podman](https://img.shields.io/badge/runtime-Podman-892CA0?logo=podman&logoColor=white)](https://podman.io/)
[![uv](https://img.shields.io/badge/uv-supported-DE5FE9)](https://docs.astral.sh/uv/)
[![Last commit](https://img.shields.io/github/last-commit/Embedded-Focus/agent-circus?logo=github)](https://github.com/Embedded-Focus/agent-circus/commits/main)
![Agents: Claude Code · Codex · Vibe CLI · OpenCode](https://img.shields.io/badge/agents-Claude%20Code%20%C2%B7%20Codex%20%C2%B7%20Vibe%20CLI%20%C2%B7%20OpenCode-lightgrey)

**[Open Protocols](#open-protocols)** ·
**[Getting Started](#getting-started)** ·
**[Working with the Environment](#working-with-the-environment)** ·
**[Authentication](#authentication)** ·
**[Configuration](#configuration)** ·
**[Container Runtimes](#container-runtimes)** ·
**[Hooks](#hooks)** ·
**[Editors](#setting-up-editors-to-work-with-acp)** ·
**[Roadmap](#roadmap)**

</div>

> [!NOTE]
> This is agent-circus 1.x, the Docker/Podman implementation. It is in
> maintenance mode and receives security updates only. The versions of
> the agent harnesses in the image (Claude Code, OpenCode, Codex, Pi,
> ...) are no longer updated.
>
> agent-circus 2.x runs agents in [Microsandbox](https://microsandbox.dev/)
> micro-VMs. It is developed on the
> [`main` branch](https://github.com/Embedded-Focus/agent-circus/tree/main).
> To stay on 1.x, see [Staying on 1.x](#staying-on-1x).

Run AI coding agents in sandboxed containers with full control over
what they can see, reach, and inherit from your host environment.

Docker and Podman are supported container runtimes. Docker is the default;
Podman, including rootless operation, can be selected from the CLI, environment,
or project configuration.

Agent Circus wraps each agent in its own container, giving you
a reproducible, isolated environment that works across machines and
projects. You decide which files agents can access, secrets stay on
the host, and a built-in firewall restricts outbound network access to
known-good destinations.

It also provides a universal configuration mechanism for operating
agent harnesses consistently. Authentication, Git identity, SSH agent
forwarding, MCP servers, environment variables, extra mounts, hooks,
ports, and data stores are declared once in project config and applied
across supported agents.

Getting started takes two commands. No files are written to your
project, no manual container setup required. Customize per-project only
when you need to.

Currently supported agents:

- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) (Anthropic)
- [Codex](https://openai.com/codex/) (OpenAI)
- [Vibe CLI](https://docs.mistral.ai/mistral-vibe/introduction) (Mistral)
- [OpenCode](https://opencode.ai/) (SST)
- [Pi](https://pi.dev/) (Earendil Works), driven through the
  [pi-acp](https://github.com/svkozak/pi-acp) adapter

IDEs interface with agents via the [Agent Client Protocol](https://agentclientprotocol.com/) (ACP).

## Open Protocols

Agent Circus is built around open interfaces instead of editor- or
vendor-specific integrations:

<p align="center">
  <img src="assets/open_protocols.svg" alt="Open protocols map showing ACP and MCP relationships" width="680" />
</p>

- [ACP — Agent Client Protocol](https://agentclientprotocol.com/) connects
  editors and IDEs to coding agents through a shared client protocol.
- [MCP — Model Context Protocol](https://modelcontextprotocol.io/) connects
  agents to tools, services, and contextual data sources.
- [Agent Skills](https://agentskills.io/) package reusable agent capabilities
  as portable, declarative instructions and resources.
- [A2A — Agent2Agent Protocol](https://a2a-protocol.org/) defines a common
  protocol for communication and task handoff between agents.

## Getting Started

### Installing the `agent-circus` Tool

The host CLI requires Python 3.11 or newer and is tested on Python 3.11–3.14.
The agent containers manage their own runtimes; the Mistral Vibe image uses
Python 3.14 independently of the Python running the host CLI.

Install the published package from PyPI with
[uv](https://docs.astral.sh/uv/getting-started/installation/):

``` shell
uv tool install agent-circus
```

It is also possible to use agent-circus without installing it explicitly. For example:

``` shell
uvx agent-circus version
```

Alternatively, install it into a Python 3.11 or newer virtual environment using `pip`:

``` shell
python3.11 -m venv agent-circus-venv
. agent-circus-venv/bin/activate
python -m pip install agent-circus
```

The `agent-circus` command is available while this virtual environment is
activated. Activate it again in a new shell before using the tool. On Linux,
the `venv` module may be provided as a separate package by your distribution.

You can use `agent-circus` from any project directory; cloning this repository
is not required. Docker or Podman must be installed on the host to build and run
the agent containers.

To install from a source checkout for development instead, run this command in
the repository root:

``` shell
uv tool install .
```

### Version Information

The `version` command includes the full Git commit. For an installation from a
local checkout, it reports that checkout's current `HEAD`. Distribution
artifacts, including packages installed from PyPI, contain the commit recorded
when they were built.

### Shell Completions

`agent-circus completion <shell>` prints a completion script for `bash`, `zsh`,
`fish`, `powershell`, or `pwsh` (defaults to `bash`), following the
`<cmd> completion <shell>` convention used by tools like `kubectl` and `gh`.
Source it directly in your shell startup file:

``` shell
source <(agent-circus completion bash)
```

Alternatively, for bash, `agent-circus completion bash --install` writes the
script to `~/.bash_completion.d/agent-circus`, a directory many bash-completion
setups auto-source, creating it if missing and leaving it untouched if already
up to date:

``` shell
agent-circus completion bash --install
```

If you use a shorter alias for `agent-circus` (e.g. `alias ac=agent-circus`),
pass `--alias` (bash only) to also define the alias and wire up its
completion in the same script:

``` shell
agent-circus completion bash --install --alias ac
```

See the [uv tool documentation](https://docs.astral.sh/uv/concepts/tools/) on how to work with tools in general.

After installing you can start right away in one of your projects
([instant mode](#instant-mode-preferred)):

``` shell
# Docker (default)
agent-circus build
agent-circus exec claude-code -- claude-agent-acp

# Podman
agent-circus build --runtime podman
agent-circus exec --runtime podman claude-code -- claude-agent-acp
```

The `exec` command automatically starts the container if it is not
running yet. There is no separate `up` step needed.

Agent Circus is not tied to ACP or editor integrations: the command
after `--` can also be a direct agent CLI such as `codex`, or a shell
such as `bash`, when you want to work inside the harness container.

**Note:** Auto-started containers are not automatically removed when
they are no longer in use. Run `agent-circus remove` to clean up idle
containers.

### Upgrading and Uninstalling

For an installation managed by `uv`, upgrade or uninstall the tool with:

``` shell
uv tool upgrade agent-circus
uv tool uninstall agent-circus
```

For an installation in an activated virtual environment, use:

``` shell
python -m pip install --upgrade agent-circus
python -m pip uninstall agent-circus
```

### Staying on 1.x

agent-circus 2.x replaces this implementation. Pin the major version to
keep 1.x:

``` shell
uv tool install 'agent-circus<2'
```

To run 1.x once without installing it:

``` shell
uvx --from 'agent-circus<2' agent-circus version
```

uv installs one version of a package as a tool, so 1.x and 2.x cannot be
installed as tools at the same time.

## Working with the Environment

There are two modes of operation:

### Instant Mode (Preferred)

Instant mode uses the templates bundled in the `agent-circus` package
directly. No files are written to your project directory. Just run
commands against any workspace:

``` shell
# Build container images
agent-circus build

# Execute a command in a container (starts it automatically)
agent-circus exec claude-code -- claude-agent-acp
agent-circus exec codex -- codex-acp
agent-circus exec opencode -- opencode
agent-circus exec pi -- pi-acp
agent-circus exec -T claude-code -- echo hello   # non-interactive

# Optionally start containers ahead of time
agent-circus up                           # start all services
agent-circus up claude-code               # start a single service

# Show status of agent containers
agent-circus ps

# Remove all related resources
agent-circus remove
agent-circus remove --volumes             # also remove named volumes
agent-circus remove --force               # don't ask for permission
```

### Updating container dependencies

Each Agent Circus release includes a baseline set of agent and tool versions.
You can select newer upstream versions without upgrading the CLI:

``` shell
agent-circus deps show
agent-circus deps update --dry-run
agent-circus deps update
agent-circus build
agent-circus up
```

`deps update` updates the complete supported dependency set: npm, uv, yq,
Claude Code, Claude Agent ACP, Bun, Claude-Mem, Codex, Codex ACP, OpenCode,
and Mistral Vibe, including its Python transitive dependencies. It accepts
stable versions and does not automatically downgrade existing dependencies.
The Node base image and apt packages are outside this updater's scope.

#### Host requirement: uv

Applying an update requires the `uv` executable on the host. Install it before
using `deps update`; no particular host Python version needs to be installed:

``` shell
curl -LsSf https://astral.sh/uv/install.sh | sh
uv --version
```

The operation also needs network access to GitHub, the Python package registry,
and the Python download service. It runs entirely on the host and does not start
or execute code inside an agent container. Agent Circus runs the following
command in a disposable copy of the effective container recipe:

``` shell
uv lock --upgrade --prerelease if-necessary --python 3.14 --no-config
```

Mistral Vibe supports Python 3.12 and newer. Agent Circus deliberately runs it
on Python 3.14 to use the current Python runtime in the controlled container
environment. For lock resolution, `uv` uses an existing Python 3.14 interpreter
or automatically downloads a managed interpreter to its host cache. This does
not require a system-wide Python installation or manual preparation. Automatic
setup can fail if downloads are disabled, for example with
`UV_PYTHON_DOWNLOADS=never`, or if the download service cannot be reached. To
diagnose that configuration directly, run:

``` shell
uv python find 3.14
```

The command only generates a lockfile; it does not create or synchronize a host
project environment. The candidate recipe is temporary, and the active
dependency selection changes only after every lookup, lock, and validation step
succeeds. Direct tool versions must be stable. Python transitive dependencies
may use a prerelease when it is required by a selected stable package; Mistral
Vibe currently has such a dependency. `--dry-run` only checks direct tool
versions; it does not prepare Python 3.14 or resolve Python
transitive dependency changes.

If `uv` fails, Agent Circus prints its captured output after removing likely
credentials. To retain diagnostics from a retry, put the global logging options
before the subcommand:

``` shell
agent-circus --log-file /tmp/agent-circus.log deps update
```

There is no persistent per-operation log unless `--log-file`, `LOGFILE`, or the
user-global logging configuration is set. Output from an earlier invocation
that did not use one of those options cannot be recovered.

Updates take effect only after rebuilding images and recreating containers.
Run `agent-circus up` after `build` to let Compose recreate containers whose
images changed. Existing running containers are not changed by `deps update`.
You can also use `agent-circus up --build` for the build/start steps.

#### Authentication

GitHub discovery uses `GITHUB_TOKEN`, falling back to `GH_TOKEN`, or anonymous
access if neither is set. For example, with a token already set in your shell:

``` shell
agent-circus deps update --dry-run
```

The token needs access to public release metadata; no repository write access
is needed. Authentication and API rate-limit errors leave the active dependency
selection unchanged. Tokens are not saved in snapshots or added to container
build arguments. npm and PyPI discovery use public registries; private registry
configuration and automatic reuse of `gh auth` credentials are not supported by
this feature.

#### Selection scope and history

In instant mode, selections live under
`$XDG_DATA_HOME/agent-circus/dependencies/`, defaulting to
`~/.local/share/agent-circus/dependencies/`. An update affects subsequent builds
in all instant-mode workspaces for that user.

In deploy mode, selections live in `.agent-circus/dependencies/` in the project
and take precedence over user-wide selections. A deployed project with no
selection uses the versions in its deployed templates. You can commit its
`selection.json` and `snapshots/` directory to share exact selections with your
team; exclude the `.lock` file. All commands accept `--workspace PATH` (`-w PATH`)
after the subcommand.

``` shell
agent-circus deps history
agent-circus deps rollback
agent-circus deps reset
agent-circus deps show --workspace /path/to/project
```

`rollback` selects the previous snapshot; repeating it switches back to the
selection you just left. `reset` selects the installed CLI release's baseline.
Both operations work without upstream access or host uv. Rebuild and run `up`
after either operation to change the containers.

Snapshots contain a version manifest (`versions.toml`), `pyproject.toml`, and
`uv.lock`. They are immutable and identified by their content hash. Successful
updates save the previous selection, including the bundled baseline, before
atomically activating the new snapshot. Failed updates leave the active
selection intact; unchanged updates do not duplicate snapshots or discard the
rollback target. Snapshots are retained until you manually remove unused ones.
Do not edit snapshot contents or remove active/previous snapshots.

`deps show` distinguishes the release baseline from locally resolved upstream
versions. Successful upstream resolution does **not** establish that the new
agents work together. Snapshots preserve versions, not downloaded artifacts or
container images: rebuilding still requires upstream artifacts to be available.
They also do not lock every npm transitive dependency, apt package, or base-image
digest, so they do not guarantee byte-for-byte reproducible images.

#### CLI upgrades and deployed templates

Instant mode uses a new release's baseline after a CLI upgrade when no explicit
selection is active. Explicit selections remain active if their recipe format
is compatible; incompatible selections produce an error instead of being
silently replaced. Use `deps reset` to switch to the installed release's
baseline. Saved baseline snapshots remain available for rollback when compatible.
Deployed projects keep their files and selection across CLI upgrades; use
`deps reset` explicitly to select the new baseline.

Updates never overwrite deployed Dockerfiles or Compose files. Builds use a
temporary copy and a build override that preserves the original Compose path
base. This first implementation recognizes recipes matching the installed
release except for supported version pins. Custom hook scripts and other copied
files are preserved; changes to Dockerfile, Compose structure, or Python project
configuration require migration before using a dependency selection.

To migrate an unsupported deployment, back up your customizations, redeploy with
`agent-circus init --deploy --force`, and reapply supported customizations through
hooks and `config.toml`. The force option overwrites deployed template files,
including hooks, so keep your backup until migration is complete.

Maintainers can continue using `make update-templates-dryrun` and
`make update-templates` to prepare the next release's bundled baseline. These
source-maintenance targets are separate from end-user dependency selections.
The manual **Dependency container smoke tests** GitHub Actions workflow builds
both template modes and checks agent version commands against the baseline or
newly resolved upstream dependencies; run it before accepting a release baseline.

### Deploy Mode

Deploy mode copies configuration files into a `.agent-circus/`
directory inside your project. Use this if you need to customize the
`Dockerfile` or `compose.yaml` per project.

``` shell
# Deploy configuration files to the workspace
agent-circus init --deploy

# All other commands work the same; deploy mode is auto-detected
agent-circus build
agent-circus exec claude-code -- claude-agent-acp

# Remove containers and deployed files
agent-circus remove --destroy             # remove containers + .agent-circus/
agent-circus remove --destroy --force     # don't ask for permission
```

When both a deployed `.agent-circus/` directory and instant mode are
available, deploy mode takes priority.

## Authentication

Each agent authenticates against its vendor's API using the
credentials already present on the host. Agent Circus seeds a private,
project-local writable copy of each vendor configuration directory and mounts
that copy into the corresponding container:

| Agent       | Seed source          | Container path                |
|-------------|----------------------|-------------------------------|
| Claude Code | `~/.claude`          | `/home/node/.claude`          |
| Codex       | `~/.codex`           | `/home/node/.codex`           |
| Vibe CLI    | `~/.vibe`            | `/home/node/.vibe`            |
| OpenCode    | `~/.config/opencode` | `/home/node/.config/opencode` |
| Pi          | `~/.pi`              | `/home/node/.pi`              |

Pi seeds selectively. A host `~/.pi` holds roughly 400 MB, most of it in
`agent/npm` (installed Pi packages) and `agent/install` (managed Pi
releases). Both contain code that would run inside the container, and
`agent/sessions` holds host-side transcripts. Agent Circus therefore copies
only `agent/settings.json` and `agent/models.json` into the Pi store. See
[Pi](#pi-pi-acp-adapter) for what that means for sessions and packages.

The copies are stored under
`~/.local/state/agent-circus/<project>/agent-config/<agent>/` with directory
permissions restricted to the current user. They are seeded only once, so
container changes do not modify host configuration and later host changes are
not copied automatically. Agent Circus merges generated settings such as MCP
servers into these writable copies before startup.

To discard a copy and seed it again from the current host configuration on the
next start, first stop the affected service and run:

```shell
agent-circus config reset codex
agent-circus config reset --all
```

Use `--force` to skip the confirmation prompt. Reset refuses to delete a config
store while its service is running.

For credential refresh or other explicit edits to the real host provider
configuration, see [Host Credentials](#host-credentials) below.

## Configuration

Agent Circus can be configured via TOML files. Settings are resolved
in this order (last wins):

1. **User-global** — `$XDG_CONFIG_HOME/agent-circus/config.toml`
   (default: `~/.config/agent-circus/config.toml`)
2. **Project-local** — `.agent-circus/config.toml` in the workspace

CLI flags override both.

> [!IMPORTANT]
> A `key = value` line belongs to the last `[table]` header above it, blank
> lines or not. A top-level key placed after `[runtime]`, `[hooks]`,
> `[ssh]`, etc. silently becomes part of that table instead of standing on
> its own, with no error or warning:
>
> ``` toml
> [runtime]
> engine = "podman"
>
> env_passthrough = ["GRAFANA_*"]  # WRONG: becomes runtime.env_passthrough
> ```
>
> Place standalone keys **before** the first `[table]` header instead.

### Initialising config with `init`

Rather than editing `config.toml` by hand, use `agent-circus init` flags to
write common options directly. This creates `.agent-circus/config.toml`
(and the directory, if absent) without copying any template files — instant
mode continues to work alongside a `config.toml`.

``` sh
# Enable SSH agent forwarding
agent-circus init --ssh

# SSH forwarding with config and known_hosts passthrough
agent-circus init --ssh \
  --ssh-config ~/.ssh/config \
  --ssh-known-hosts ~/.ssh/known_hosts

# Shadow secret files
agent-circus init --shadow .env --shadow .env.local

# Git config with commit signing
agent-circus init --git --git-signing-key ~/.ssh/id_ed25519.pub

# Combine with full deploy
agent-circus init --deploy --ssh --git --shadow .env
```

All flags are additive and idempotent: running them again merges into the
existing `config.toml` without overwriting unrelated keys.

| Flag | Description |
|---|---|
| `--ssh` | Add `[ssh]` table to enable SSH agent forwarding |
| `--ssh-config PATH` | Set `ssh.config_path` (implies `--ssh`) |
| `--ssh-known-hosts PATH` | Set `ssh.known_hosts_path` (implies `--ssh`) |
| `--shadow TEXT` | Append a path to the `shadow` list (repeatable) |
| `--git` | Add `[git]` table to enable Git config forwarding |
| `--git-config PATH` | Set `git.config_path` (implies `--git`) |
| `--git-signing-key PATH` | Set `git.signing_key_path` (implies `--git`) |
| `--hosts-pattern TEXT` | Append a pattern to `hosts.patterns` (repeatable) |
| `--ca-cert-pattern TEXT` | Append a pattern to `ca_certs.patterns` (repeatable) |
| `--env-pattern TEXT` | Append a pattern to `env_passthrough` (repeatable) |
| `--git-worktree-mirror` | Set `git.worktree_mirror = true` and write `AGENTS.md` |

### Container Runtimes

Docker and Podman are supported container runtimes. Docker is the default.
Podman supports rootless workflows and uses `podman compose`, which delegates
to an installed Compose provider such as `podman-compose` or Docker Compose.

Select the runtime with, in priority order:

1. CLI option:
   ``` shell
   agent-circus up --runtime podman
   agent-circus build --runtime docker
   ```
2. Environment variable:
   ``` shell
   AGENT_CIRCUS_RUNTIME=podman agent-circus up
   ```
3. Config file:
   ``` toml
   [runtime]
   engine = "podman"
   ```
4. Default:
   ``` text
   docker
   ```

The CLI option always wins over the environment. For example, this uses Docker:

``` shell
AGENT_CIRCUS_RUNTIME=podman agent-circus up --runtime docker
```

Because Podman's Compose command delegates to an external provider, exact
Compose behavior can depend on which provider and version are installed. Agent
Circus logs runtime and provider version details at debug level to help diagnose
provider-specific behavior.

For Agent Circus-managed writable state, such as project-local agent config
stores and data stores, Podman services use `userns_mode: keep-id` so rootless
containers can access host-owned state directories without recursively changing
host ownership with Podman's `U` volume option. The `[host_credentials]` auth
file mounts (see [Host Credentials](#host-credentials)) use the same Podman
user namespace behavior, but still point at the real host credential file.

### Shadowing Files

The `shadow` setting prevents host files from leaking into containers
by overlaying them with `/dev/null` bind mounts:

``` toml
shadow = [".env", ".env.local"]
```

This is useful for keeping API keys and other secrets in `.env` files
out of agent containers.

### MCP Servers

[MCP](https://modelcontextprotocol.io/) servers run as sidecar
containers. Agent Circus starts them automatically and injects the
server URLs into every agent's native configuration.

Add entries to `config.toml`:

``` toml
[[mcp_servers]]
name = "filesystem"
image = "mcp/filesystem:latest"
```

Optional fields: `port` (default `8080`), `transport` (default
`streamable-http`), `path` (default `/mcp`), `env`, `command`,
`volumes`, and `install_ca_certs` (default `false`).

Configured `[hosts]` entries and `[ca_certs]` files are also forwarded to MCP
sidecars. Set `install_ca_certs = true` for an MCP image that provides
`/bin/sh`, `cp`, and `update-ca-certificates`; Agent Circus then installs the
mounted certificates as root using a Docker Compose `post_start` hook. Leave it
disabled for images that use another trust-store mechanism.

Check running sidecars with `agent-circus ps --mcp`.

To use an MCP server that is already running, configure its network URL instead
of an image:

```toml
[[mcp_servers]]
name = "existing"
url = "http://host.docker.internal:9000/mcp"
transport = "streamable-http"
```

Each entry must define exactly one of `image` or `url`. URL-based entries only
inject agent configuration; Agent Circus does not create, start, stop, or show a
sidecar for them. On Linux, `host.docker.internal` is mapped through Docker's
`host-gateway`. The host server must listen on an address reachable from Docker,
such as `0.0.0.0`; a service bound only to host `127.0.0.1` is generally not
reachable from a bridge-network container.

External MCP servers currently support unauthenticated HTTP or HTTPS access
only. Authentication headers, tokens, OAuth, client certificates, and access to
an existing host stdio process are not supported.

To run an MCP server as a local stdio child process inside each agent container,
install its executable in the agent image and configure it without `image` or
`url`:

```toml
env_passthrough = ["re:^GITHUB_"]

[[mcp_servers]]
name = "github"
transport = "stdio"
command = "github-mcp-server"
args = ["stdio"]
env_vars = ["GITHUB_PERSONAL_ACCESS_TOKEN", "GITHUB_HOST"]
```

Install the GitHub MCP server in every agent image with a `base_root` build
hook. This example installs version 1.2.0 for x86-64 agent images:

```toml
[hooks]
base_root = """
curl -fsSL \
  https://github.com/github/github-mcp-server/releases/download/v1.2.0/github-mcp-server_Linux_x86_64.tar.gz \
  | tar -xz -C /usr/local/bin github-mcp-server
chmod 0755 /usr/local/bin/github-mcp-server
"""
```

If the configuration already defines `hooks.base_root`, append these commands
to that hook instead of adding a second `[hooks]` table. Rebuild the agent images
after changing a build hook.

Stdio entries require `command`; `args` and `env_vars` are optional lists of
strings. They do not create Compose sidecars. The command must be available in
every agent image, for example through a build hook.

Environment forwarding has two steps: `env_passthrough` makes variables from the
host available in the agent container, while `env_vars` tells MCP clients such
as Codex which variable names may be forwarded to the stdio child process. Only
the names are written to generated agent configuration; secret values remain in
the environment.

### Local LLM via llama.cpp (OpenCode)

**Note**: Experimental feature; might change when implementing a future plugin mechanism.

Add a `[llama_cpp]` table to `config.toml` to run a
[llama.cpp](https://github.com/ggml-org/llama.cpp) server as a sidecar
container and wire it into OpenCode as a local provider. When enabled,
Agent Circus starts the sidecar automatically alongside the `opencode`
container and injects the provider configuration into `opencode.json` so
OpenCode uses the local model without any manual setup.

``` toml
[llama_cpp]
# All fields are optional — defaults shown below
model = "ggml-org/gemma-3-1b-it-GGUF/gemma-3-1b-it-Q4_K_M.gguf"
models_cache = "${HOME}/.cache/huggingface"
context_size = 2048
extra_args = []
```

Fields:

| Field | Required | Default | Description |
|---|---|---|---|
| `model` | no | `ggml-org/gemma-3-1b-it-GGUF/gemma-3-1b-it-Q4_K_M.gguf` | Model passed to `llama-server -m`. Accepts a HuggingFace path (`owner/repo/file.gguf`) or a local path inside the container. |
| `models_cache` | no | `${HOME}/.cache/huggingface` | Host directory bind-mounted into the sidecar so downloaded models survive restarts. Use an absolute path or Compose environment interpolation (`${HOME}/…`); `~` is not supported. |
| `context_size` | no | `2048` | Context window size passed to `--ctx-size`. |
| `extra_args` | no | `[]` | List of additional raw flags appended to the `llama-server` command. |

When `[llama_cpp]` is present, Agent Circus:

1. Starts a `llama-cpp` sidecar using `ghcr.io/ggml-org/llama.cpp:server`.
2. Bind-mounts `models_cache` to `/models` inside the sidecar and sets
   `HF_HOME=/models` so the HuggingFace model cache is preserved across
   restarts — models are only downloaded on first use.
3. Adds `depends_on: llama-cpp` to the `opencode` service so the sidecar
   starts first.
4. Merges a `provider` block into `opencode.json` pointing OpenCode at
   `http://llama-cpp:8080/v1`.

The model identifier used inside OpenCode is derived from the filename stem
of `model` — for example, `gemma-3-1b-it-Q4_K_M.gguf` becomes
`gemma-3-1b-it-Q4_K_M`.

> **CPU-only.** The `ghcr.io/ggml-org/llama.cpp:server` image runs on CPU.
> GPU-enabled images (e.g. `server-cuda`) require additional Docker configuration
> and are not currently supported by Agent Circus.

> **OpenCode only.** The llama.cpp sidecar is started unconditionally when
> `[llama_cpp]` is present, but the provider injection only targets the
> `opencode` service. Other agents are unaffected.

### Claude-Mem (Claude Code)

**Note**: Experimental feature; might change when implementing a future plugin mechanism.

Add a `[claude_mem]` table to `config.toml` to enable
[Claude-Mem](https://docs.claude-mem.ai/) for Claude Code. Claude-Mem captures
observations from Claude Code sessions and makes project knowledge available to
future sessions.

``` toml
[claude_mem]
enabled = true
```

When enabled, Agent Circus:

1. Passes `CLAUDE_MEM_ENABLED=true` as a build argument to the `claude-code`
   image, which installs the Claude-Mem package into it (see the rebuild note
   below).
2. Mounts a workspace-scoped Claude-Mem data directory at
   `/home/node/.claude-mem`.
3. Sets `CLAUDE_MEM_DATA_DIR=/home/node/.claude-mem` for the `claude-code`
   service.
4. Runs Claude-Mem setup idempotently when the `claude-code` container starts.
5. Starts the Claude-Mem worker if it is not already running.

Claude-Mem data is stored under
`~/.local/state/agent-circus/<project>/data/claude-mem/` on the host. Each
workspace gets its own memory store, so knowledge from different projects or
customers is not mixed. Disabling `[claude_mem]` stops mounting and starting
Claude-Mem and removes it from the next image build, but does not delete the
existing memory data.

Fields:

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `enabled` | no | `false` | Enable Claude-Mem for supported services |
| `scope` | no | `workspace` | Memory scope; currently only `workspace` is supported |
| `services` | no | `["claude-code"]` | Services that receive Claude-Mem; currently only `claude-code` is supported |

Claude-Mem uses its own default provider configuration. If you configure
provider API keys with Claude-Mem, forward them with `env_passthrough` so secret
values remain outside Agent Circus config files.

``` toml
env_passthrough = ["CLAUDE_MEM_GEMINI_API_KEY", "CLAUDE_MEM_OPENROUTER_API_KEY"]
```

> **Claude Code only.** Claude-Mem support currently targets the `claude-code`
> service. Other supported Claude-Mem IDEs and CLIs are not wired up by Agent
> Circus yet.

> **Rebuild required**: Claude-Mem is baked into the `claude-code` image only
> when `[claude_mem].enabled` is `true` at build time. Run
> `agent-circus build claude-code` (or `agent-circus up --build`) after
> enabling `[claude_mem]`; without a rebuild the container starts with a
> warning and Claude-Mem stays inactive until the image is built with the
> package. Disabling `[claude_mem]` takes effect on the next rebuild.

> **Compatible with `[host_credentials]`**: enabling direct host credential
> mounts for `claude-code` (see [Host Credentials](#host-credentials)) does
> not conflict with `[claude_mem]` — Claude-Mem's plugin files and the OAuth
> credentials file live at different paths within the config directory.

### Pi (pi-acp adapter)

Pi runs inside the container like the other agents. The
[pi-acp](https://github.com/svkozak/pi-acp) adapter speaks ACP over the
container's stdin and stdout, and starts `pi --mode rpc` as a child process:

``` shell
agent-circus exec pi -- pi-acp
```

Two pins decide what gets installed. Both live in the service's build args
and are tracked by `ac deps show` and `make update-templates`:

| Pin               | Installs                                    |
|-------------------|---------------------------------------------|
| `PI_VERSION`      | `@earendil-works/pi-coding-agent` (the `pi` CLI) |
| `PI_ACP_VERSION`  | `pi-acp` (the ACP adapter)                   |

**State that persists.** The project config store mounts at `/home/node/.pi`,
one level above Pi's own `~/.pi/agent`. That is deliberate: pi-acp stores its
session map in `~/.pi/pi-acp/session-map.json`, so sessions and the adapter's
mapping survive container removal together. You can resume those sessions in
`pi` directly with `/resume`.

**State that does not cross the boundary.** The host `~/.pi` is not mounted.
Only `settings.json` and `models.json` are seeded, once, into the project
store. Host Pi extensions, packages, and sessions stay on the host, so
extensions that must be available inside the container belong in the image.
Install them in the `base-user.sh` hook file (deploy mode), which runs during the
image build:

``` bash
# .agent-circus/hooks/base-user.sh
npm install -g <pi-package>
```

**Credentials.** Pi stores provider credentials in `~/.pi/agent/auth.json`. To
reuse host credentials, enable the service:

``` toml
[host_credentials]
services = ["pi"]
```

Without that, keep container-local credentials by starting Pi interactively
once per project (`agent-circus exec pi -- pi`) and configuring the provider
there. pi-acp offers the same path from an ACP client that supports terminal
auth: `pi-acp --terminal-login`.

**Limits to know about.**

- pi-acp does not delegate filesystem or terminal operations back to the
  editor (`fs/*` and `terminal/*`). Pi reads, writes, and executes inside the
  container. This is the intended sandbox boundary.
- Agent Circus does not yet translate `[[mcp_servers]]` into Pi's
  `~/.pi/agent/mcp.json` format. Configure Pi's MCP servers inside the
  container for now.
- pi-acp is an MVP-stage adapter that expects minor breaking changes. Pin
  `PI_ACP_VERSION` and bump it deliberately.

### Host Credentials

> [!IMPORTANT]
> This replaces the old `agent-circus exec <service> --host-config` flag,
> which no longer exists. There is no `[host_config]` setting — the table is
> called `[host_credentials]`, and it only ever mounts a single credential
> file per agent, never the whole configuration directory.

Add a `[host_credentials]` table to `config.toml` to bind-mount an agent's
authentication file directly from its real host path, read-write, instead of
going through the project-local copy:

``` toml
[host_credentials]
services = ["codex"]
```

Only the single file below is mounted from the host; everything else in that
agent's configuration directory (settings, MCP-server merges, Claude-Mem
plugin files, etc.) is unaffected and still goes through the normal
project-local copy described in [Authentication](#authentication).

| Agent          | Host credential file                | Container path                              |
|----------------|--------------------------------------|----------------------------------------------|
| `claude-code`  | `~/.claude/.credentials.json`       | `/home/node/.claude/.credentials.json`      |
| `codex`        | `~/.codex/auth.json`                | `/home/node/.codex/auth.json`               |
| `mistral-vibe` | `~/.vibe/.env`                      | `/home/node/.vibe/.env`                     |
| `opencode`     | `~/.local/share/opencode/auth.json` | `/home/node/.local/share/opencode/auth.json`|
| `pi`           | `~/.pi/agent/auth.json`             | `/home/node/.pi/agent/auth.json`            |

Two of these paths are governed by variables, not fixed locations:

- `codex`'s auth file lives under `$CODEX_HOME`, defaulting to `~/.codex`.
- `opencode`'s auth file follows the XDG Base Directory spec and lives under
  `$XDG_DATA_HOME/opencode/`, defaulting to `~/.local/share/opencode/` — a
  different directory tree than `$XDG_CONFIG_HOME/opencode` (`~/.config/opencode`),
  which is where Agent Circus mounts `opencode`'s regular config.

Agent Circus always targets the **default** location (`${HOME}/.codex/...`,
`${HOME}/.local/share/opencode/...`) regardless of whether `$CODEX_HOME` or
`$XDG_DATA_HOME` are customized on the host — the same limitation that already
applies to `models_cache` and `seed_from` elsewhere in `config.toml`. If you've
relocated either directory, the mount in `[host_credentials]` will not follow it.

Because this is a direct bind mount of the real file, writes made inside the
container (e.g. a login/refresh flow) land immediately on the host — no
`config reset` or container recreation dance required:

```shell
agent-circus exec codex -- codex login
```

If the credential file does not exist yet (e.g. the agent has never logged in
on this host), Agent Circus creates an empty placeholder file first so Docker
does not create a directory at that path instead.

`services` lists which agents use this mount; omit it or set `services = []`
to disable the feature. Settings merge shallow and last-wins across config
layers (see [Configuration](#configuration)), so a project-local
`.agent-circus/config.toml` can override a user-global `[host_credentials]`
table wholesale — including setting `services = []` to opt out of a
globally-enabled setting for one project.

### Additional Directories

Use the `[[additional_dirs]]` array to mount extra host directories into
every agent container. Directories appear under `/workspaces/<name>` alongside
the primary project at `/workspace`.

``` toml
[[additional_dirs]]
path = "/home/user/shared-libs"
readonly = true

[[additional_dirs]]
path = "/home/user/other-project"
# readonly defaults to false
# name defaults to the basename of path
name = "other-project"
```

Fields:

| Field | Required | Default | Description |
|---|---|---|---|
| `path` | yes | — | Absolute path on the host |
| `readonly` | no | `false` | Mount read-only when `true` |
| `name` | no | basename of `path` | Container mount name (`/workspaces/<name>`) |

### Data Stores

Use the `[[data_stores]]` array to persist data across container restarts on a
per-project basis. Each named store is a directory kept under
`~/.local/state/agent-circus/<project>/data/<name>/` on the host and
bind-mounted into configured agent containers.

``` toml
[[data_stores]]
name = "memory"
# mount_path defaults to /home/node/.local/share/agent-circus/<name>

[[data_stores]]
name = "bashhistory"
mount_path = "/commandhistory"
```

Fields:

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `name` | yes | — | Store name; used as the host subdirectory |
| `mount_path` | no | `/home/node/.local/share/agent-circus/<name>` | Container mount path |
| `services` | no | all agent services | Services that receive the store |
| `seed_from` | no | unset | Host directory copied into the store before first container start; use an absolute path or environment interpolation like `${HOME}/.codex` |
| `seed_mode` | no | `once` | Seed copy behavior; currently only `once` is supported |

Seeded stores are useful when you want a writable, project-local copy of other
host state. Tilde paths such as `~/.local/share/tool` are rejected; use an
absolute path or environment interpolation such as
`${HOME}/.local/share/tool`.

Seeding currently happens only once per data store. After the first successful
seed copy, later container starts keep the data store's existing contents and do
not re-copy from `seed_from`. Optional always-on seeding will be added in a
future release. To re-initiate seeding for a user-defined data store, remove the store directory
(`~/.local/state/agent-circus/<project>/data/<name>/`) before starting the
container again. If you want to keep the existing store contents and only allow
another seed copy into it, remove the store's `.agent-circus-seeded` marker
file instead.

**Bash history.** The container image configures shells to write history to
`/commandhistory`. Adding a `bashhistory` data store (as shown above) makes
that history survive container restarts. Without a data store, history is kept
only for the lifetime of the container.

### Port Forwarding

Use the `[[port_forwards]]` array to publish a container port on the host.
Each entry applies to one explicit agent service.

``` toml
[[port_forwards]]
service = "codex"
container_port = 3333
host_port = 3333
# host defaults to 127.0.0.1
# protocol defaults to tcp
```

For example, to reach the lean-ctx dashboard from the host, publish port
`3333` and run the dashboard inside the container bound to the container
network interface:

``` sh
lean-ctx dashboard --host=0.0.0.0 --port=3333
```

The process inside the container must bind to `0.0.0.0` or the container
network interface. If it binds only to `127.0.0.1` inside the container,
Docker port publishing cannot reach it from the host.

Fields:

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `service` | yes | - | Agent service to expose |
| `container_port` | yes | - | Port inside the container |
| `host_port` | no | `container_port` | Port on the host |
| `host` | no | `127.0.0.1` | Host bind address |
| `protocol` | no | `tcp` | `tcp` or `udp` |

Agent Circus binds forwarded ports to `127.0.0.1` by default. Use
`host = "0.0.0.0"` only when the UI or API should be reachable from other
machines on the network.

Published ports are set when Docker creates the container. If port forwarding
configuration changes for an already-created service, recreate the container:

``` sh
agent-circus remove
agent-circus up codex
```

Host port collisions are left to Docker Compose. If the requested host port is
already in use, Docker reports its normal error. Agent Circus only publishes
the port; it does not check whether a process is listening inside the
container.

### SSH Agent Forwarding

Add an `[ssh]` table to `config.toml` to forward your host SSH agent into
agent containers. This lets agents interact with Git servers (e.g. GitHub)
over SSH without any key material entering the container — all private key
operations stay on the host.

``` toml
[ssh]
```

The host's SSH agent socket (`$SSH_AUTH_SOCK`) is mounted read-only at
`/run/ssh-agent.sock` inside each container, and `SSH_AUTH_SOCK` is set
accordingly.

> **Note:** `SSH_AUTH_SOCK` must be set in your environment when running
> `agent-circus`. If it is not, agent-circus will report an error.

#### Starting an SSH agent on the host

**Linux — desktop session (GNOME, KDE, etc.)**

Most desktop environments start an SSH agent automatically as part of the
session. `SSH_AUTH_SOCK` is usually already set; verify with:

``` sh
echo $SSH_AUTH_SOCK
```

**Linux — systemd user service**

For headless or server setups, enable the systemd SSH agent user service:

``` sh
systemctl --user enable --now ssh-agent
```

Add the following to your shell profile (e.g. `~/.bashrc` or `~/.zshrc`) to
make the socket available in new shells:

``` sh
export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/ssh-agent.socket"
```

**Linux — manual (one-off)**

Start a temporary agent in your current shell session:

``` sh
eval $(ssh-agent)
```

**macOS**

macOS integrates the system keychain as an SSH agent; `SSH_AUTH_SOCK` is set
automatically in GUI and terminal sessions. No extra setup is needed.

#### Loading keys into the agent

Once the agent is running, add your key(s):

``` sh
ssh-add ~/.ssh/id_ed25519
# or to add all default keys:
ssh-add
```

On macOS you can persist keys across reboots in the keychain:

``` sh
ssh-add --apple-use-keychain ~/.ssh/id_ed25519
```

#### Passing SSH config and known_hosts

By default only the agent socket is forwarded. To also make your SSH config
and known hosts available inside containers, add the optional fields:

``` toml
[ssh]
config_path = "~/.ssh/config"
known_hosts_path = "~/.ssh/known_hosts"
```

Both fields are optional and independent of each other. Tilde (`~`) is
expanded to your home directory. The files are mounted read-only at
intermediate paths and copied into `/home/node/.ssh/` at container startup
with correct ownership — no key material is involved.

> **Rebuild required**: The copy logic lives in `docker-entrypoint.sh`
> which is baked into the image. Run `agent-circus build` after enabling
> these options for the first time.

> **IdentityFile directives**: If your `~/.ssh/config` references local key
> paths (e.g. `IdentityFile ~/.ssh/id_ed25519`), those paths won't exist
> inside the container. This is harmless — SSH falls back to the forwarded
> agent automatically when a referenced file is absent.

### Git Configuration

Add a `[git]` table to `config.toml` to forward your host Git configuration
into agent containers, giving agents the correct identity for commits and
enabling SSH commit signing.

``` toml
[git]
config_path = "~/.gitconfig"              # optional, defaults to ~/.gitconfig
signing_key_path = "~/.ssh/id_ed25519.pub"  # optional
worktree_mirror = true                    # optional, see below
```

The host gitconfig is mounted read-only at `/run/git-host/config`. At container
startup the entrypoint generates `/home/node/.gitconfig` using git's native
`[include]` mechanism:

``` ini
[include]
    path = /run/git-host/config
[user]
    signingkey = /run/git-host/signingkey.pub   # only when signing_key_path is set
```

All portable settings (name, email, aliases, …) flow through the include
unchanged. Only `user.signingkey` is overridden to point to the container-local
path, resolving the host-absolute-path issue without rewriting the original file.
The public key is not copied into `~/.ssh`; when `signing_key_path` is set it is
mounted at `/run/git-host/signingkey.pub`.

SSH commit signing still uses your private key through the forwarded SSH agent.
Load the matching private key on the host before starting or using the
container, e.g.:

``` sh
ssh-add ~/.ssh/id_ed25519
```

Inside the container, `ssh-add -l` should list the key and `git config --global
--get user.signingkey` should print `/run/git-host/signingkey.pub`.

> **Rebuild required**: The entrypoint logic is baked into the image.
> Run `agent-circus build` after enabling `[git]` for the first time.

> **`[include]` directives** in your gitconfig that reference other host paths
> (e.g. `~/.gitconfig.local`) will silently produce no-ops inside the container.
> Extract the portable parts into the forwarded file or use `config_path` to
> point at a dedicated container-friendly config.

#### Worktree support (`worktree_mirror`)

Set `worktree_mirror = true` when the repository is also used outside the
containers and you need transparent Git worktree support.

This adds a second bind mount for the workspace at its exact host absolute path
inside every agent container (in addition to the standard `/workspace` mount).
Both paths point to the same directory, so Git's recorded absolute paths are
valid inside the container — `git worktree list`, `git worktree add`, and all
other operations that consume or emit absolute paths work without any manual
path rewriting.

Enable it via `agent-circus init`:

``` sh
agent-circus init --git-worktree-mirror
```

This also writes a managed `## Git Operations` section to `AGENTS.md` in the
workspace, instructing agents to use the host path (e.g.
`/home/user/projects/myrepo`) rather than `/workspace` for Git operations.
The section is bounded by HTML comment markers and updated idempotently on
subsequent runs.

> **Note:** The host path of the workspace is embedded in `AGENTS.md` at init
> time. Re-run `agent-circus init --git-worktree-mirror` if the repository is
> moved to a different location on the host.

agent-circus does not run in a linked worktree (a directory created with
`git worktree add`). Its Git metadata lives in the main repository, outside
the containers, so Git cannot work inside them. `up` and `exec` fail with an
error when the workspace or one of its parent directories is a linked
worktree. Run agent-circus from the main checkout and create or change
worktrees there. `ps`, `rm`, and `destroy` still work, so you can remove
containers that were created in a worktree earlier.

### CA Certificates

Add a `[ca_certs]` table to `config.toml` to forward selected CA certificates from the
host into agent containers. This is needed when agents make HTTPS requests to internal
services signed by a private or corporate CA.

``` toml
[ca_certs]
patterns = ["corp-*.crt", "my-vpn-ca.crt", "re:internal"]
# path = "/usr/local/share/ca-certificates"   # optional, defaults as above
```

Certificates whose **filename** matches a pattern are bind-mounted at
`/run/ca-host/<filename>` and installed into the container's system trust store by the
entrypoint (`update-ca-certificates`), making them trusted for all tools (curl, git,
npm, etc.).

Pattern syntax is the same as `[hosts]`: fnmatch glob by default, `re:` prefix for regex.

Use `agent-circus init` to write patterns:

``` sh
agent-circus init --ca-cert-pattern "corp-*.crt" --ca-cert-pattern "vpn-ca.crt"
```

> **Rebuild required**: `install-ca-certs.sh` and its sudoers rule are baked into the
> image. Run `agent-circus build` after enabling `[ca_certs]` for the first time.

### Host Entries

Add a `[hosts]` table to `config.toml` to forward selected entries from the host's
`/etc/hosts` into agent containers. This is useful for reaching internal servers, VPN
targets, or other hosts that are only resolvable on the host machine.

``` toml
[hosts]
patterns = ["*.corp.internal", "myserver", "re:\\.vpn\\.example\\.com$"]
# file = "/etc/hosts"   # optional, defaults to /etc/hosts
```

Matching entries are injected via Docker Compose's `extra_hosts` mechanism, which adds
them to `/etc/hosts` inside every agent container.

**Pattern syntax:**

| Pattern | Syntax | Example |
|---------|--------|---------|
| `*.corp.internal` | fnmatch glob (default) | matches `foo.corp.internal` |
| `myserver` | exact glob | matches only `myserver` |
| `re:\.vpn\.` | Python regex (prefix `re:`) | matches any name containing `.vpn.` |

- Matching is case-insensitive.
- If **any** name on a hosts line matches, **all** names from that line are forwarded
  (e.g. if `myserver.corp.internal` matches, `myserver` is also forwarded — preserving
  alias semantics).

Use `agent-circus init` to write patterns without editing `config.toml` directly:

``` sh
agent-circus init --hosts-pattern "*.corp.internal" --hosts-pattern "myserver"
```

The flag is additive and idempotent: running it again merges new patterns without
duplicating existing ones.

### Environment Variables

Two complementary mechanisms control environment variables in containers:

| Mechanism | When | Use for |
|-----------|------|---------|
| `[env]` table | **Build time** — baked into the image as `ENV` instructions | Stable toolchain paths, non-secret config |
| `env_passthrough` list | **Runtime** — forwarded from the host when the container starts | Secrets, tokens, values that change per session |

#### `[env]` — bake into the image

Each entry is injected as a Docker `ENV` instruction at the end of the base build stage,
so `$VARNAME` is expanded relative to the image's current value — not the host shell.

``` toml
[env]
GOPATH = "/home/node/go"
PATH = "/usr/local/go/bin:$PATH"
```

This only affects **instant mode**. In deploy mode add `ENV` lines directly to
`.agent-circus/Dockerfile`.

#### `env_passthrough` — forward from the host at runtime

Variable **values** are never stored in any config or override file — Docker Compose
reads them directly from the host environment when the container starts.

``` toml
env_passthrough = ["MY_CORP_*", "re:^VAULT_", "ANTHROPIC_API_KEY"]
```

Pattern syntax is the same as `[hosts]` and `[ca_certs]`: fnmatch glob by default,
`re:` prefix for regex, case-insensitive.

``` sh
agent-circus init --env-pattern "MY_CORP_*" --env-pattern "re:^VAULT_"
```

#### Combined example

A typical Go project that needs a corporate proxy and a rotating API token:

``` toml
# Bake the Go toolchain path into the image once (stable, non-secret).
[env]
GOPATH = "/home/node/go"
PATH = "/usr/local/go/bin:$PATH"
GOPROXY = "https://proxy.corp.internal/go,direct"

# Forward secrets and session-specific values from the host at runtime.
env_passthrough = ["ANTHROPIC_API_KEY", "MY_CORP_*", "re:^VAULT_"]
```

### `[logging]` — log level and file

Control logging from your user-global `config.toml`
(`~/.config/agent-circus/config.toml`):

``` toml
[logging]
level = "DEBUG"                      # DEBUG | INFO | WARNING | ERROR | CRITICAL
file  = "/tmp/agent-circus.log"      # optional; omit to log to stdout only
```

The `--log-level` and `--log-file` CLI flags (and their `LOGLEVEL` / `LOGFILE`
environment variables) take precedence over `config.toml`.  This section is
read from the **user-global** config only — project-local logging config is
not supported because logging is initialised before the workspace is known.

## Hooks

Hooks let you inject custom shell commands into the Docker image build,
without modifying the shared `Dockerfile`.

| Script | Runs as | When | Typical use |
|---|---|---|---|
| `base-root.sh` | `root` | Build time | Install apt packages, system-level configuration |
| `base-user.sh` | `node` | Build time | Install npm/uv/pip packages, user-level tooling |
| `startup.sh` | `node` | Container start | Project-specific runtime setup |

Build scripts are optional and removed from the image after execution.
`startup.sh` is read directly from the bind-mounted workspace at container
start — changes take effect immediately without a rebuild.

### Inline hooks via `config.toml` (instant mode)

In instant mode you can define hook content directly in `config.toml` using
the `[hooks]` table.  This works without a `.agent-circus/` directory and is
ideal for user-global hooks that apply to every project:

``` toml
[hooks]
base_root = """
apt-get update && apt-get install -y ripgrep fd-find
"""

base_user = """
npm install -g @myorg/custom-tool
curl -fsSL https://my-tool.sh | sh
"""

startup = """
uv sync
"""
```

Values are multi-line TOML strings written verbatim as shell scripts. A
`#!/usr/bin/env bash` shebang is prepended automatically when absent.  If
both a `[hooks]` table and project hook files exist, `config.toml` wins.

> **Note:** `startup.sh` defined in `config.toml` is written to the XDG state
> directory and bind-mounted read-only into the container at
> `/run/startup-hook/startup.sh` — *outside* the workspace bind-mount, so it
> leaves no files in your project directory. The entrypoint runs it in
> preference to a `startup.sh` file in `.agent-circus/hooks/`, so `config.toml`
> takes precedence. `base_root` and `base_user` are ignored in deploy mode —
> place those scripts in `.agent-circus/hooks/` directly.
>
> Earlier releases mounted `config.toml` startup hooks inside the workspace
> instead, and the container runtime sometimes left a zero-byte placeholder at
> `.agent-circus/hooks/startup.sh` that the project user could not delete. Agent
> Circus removes such leftovers automatically on `ac rm`, `ac destroy`, and
> service start, and drops the `hooks` directory once it is empty. When the
> file is owned by `root` and undeletable from the host, it is removed by a
> short-lived root container; if no local image exists for that, the log tells
> you how to delete it manually (`sudo rm -f`).

### Hook files (deploy mode)

In deploy mode, place scripts under `.agent-circus/hooks/`:

``` shell
# .agent-circus/hooks/base-root.sh
apt-get update \
    && apt-get install -y ripgrep
```

``` shell
# .agent-circus/hooks/base-user.sh
npm install -g @myorg/custom-tool
```

``` shell
# .agent-circus/hooks/startup.sh
# Sync project dependencies and start an SSH tunnel to an internal host.
uv sync
autossh -M 0 -f -N -L 5432:db.internal:5432 tunnel-user@bastion.internal
```

## Setting up Editors to Work with ACP

### Emacs

This is a working [agent-shell](https://github.com/xenodium/agent-shell) configuration based `agent-circus`:

``` emacs-lisp
(defconst rpo/agent-shell--container-workspace-path "/workspace/"
  "The workspace path inside agent containers.")

(defun rpo/agent-shell--resolve-container-path (path)
  "Resolve PATH between local filesystem and container workspace.

For example:

- /workspace/README.md
    => /home/xenodium/projects/kitchen-sink/README.md
- /home/xenodium/projects/kitchen-sink/README.md
    => /workspace/README.md"
  (let* ((cwd (file-name-as-directory (expand-file-name (agent-shell-cwd))))
         (guest-path rpo/agent-shell--container-workspace-path)
         ;; The agent chooses PATH. Collapse ".." before the prefix tests,
         ;; or a path such as CWD/../../.bashrc leaves the project.
         (path (expand-file-name path)))
    (cond
     ;; Local -> container
     ((string= (file-name-as-directory path) cwd)
      guest-path)
     ((string-prefix-p cwd path)
      (concat guest-path (string-remove-prefix cwd path)))
     ;; Container -> local
     ((not agent-shell-text-file-capabilities)
      (error "Refuse to resolve to local filesystem with text file capabilities disabled: %s" path))
     ((string-prefix-p guest-path path)
      (let ((local-path (concat cwd (string-remove-prefix guest-path path))))
        ;; This test follows symlinks, so a link cannot leave the project.
        (if (file-in-directory-p local-path cwd)
            local-path
          (error "Resolves to path outside of working directory: %s" path))))
     (t
      (error "Unexpected path outside of workspace folder: %s" path)))))

(defun rpo/agent-shell-circus-runner-multi (buffer)
  "Return the agent-circus exec command prefix to run for BUFFER's agent.

Looks up the agent identifier in BUFFER's `agent-shell' config and
selects the matching `agent-circus exec` service, defaulting to
\"claude-code\" when no identifier-specific override is found.

Works in both instant mode and deploy mode."
  (let* ((cfg (agent-shell-get-config buffer))
         (id  (map-elt cfg :identifier))
         (service
          (pcase id
            ('claude-code "claude-code")
            ('codex "codex")
            ('mistral-vibe "mistral-vibe")
            ('opencode "opencode")
            ('pi "pi")
            (_ "opencode"))))
    (list "agent-circus" "--log-level" "DEBUG" "--log-file" "/tmp/agent-circus.log" "exec" service "--")))

(use-package agent-shell
  :ensure t
  :config
  (setq agent-shell-mistral-authentication
        (agent-shell-mistral-make-authentication :api-key "ignored"))
  (setq acp-logging-enabled t)
  (setq agent-shell-command-prefix #'rpo/agent-shell-circus-runner-multi)
  (setq agent-shell-path-resolver-function #'rpo/agent-shell--resolve-container-path)
  (setq agent-shell-file-completion-enabled t))
```

## Roadmap

Planned areas of work include:

- Expanded Docker and Podman compatibility testing across runtime and Compose
  provider versions, plus continued hardening for additional container engines.
- A plugin mechanism that keeps core isolation features small and focused while
  making integrations easier to add, share, and select per project.

### Plugin Mechanism

The plugin infrastructure is intended to separate core mechanisms such
as filesystem and network isolation from optional components. New
agent harnesses, sidecars, and integrations should be addable without
changing the core, and add-ons such as llama.cpp or Claude-Mem should
become easier to package, share, and enable only where they are
needed, e.g. per-project.

## Disclosure: AI-Assisted Development

This project is in large parts AI-generated code. However, humans
manage the architecture and perform code reviews of those parts which
are generated by AI.

Furthermore, this is a self-hosting project. Agents working on this
project are running inside what `agent-circus` provides. To reduce
model risk, AI systems from different vendors are assigned distinct
roles in the development process (implementation, testing, and
security review).
