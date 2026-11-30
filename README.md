<div align="center">

<img src="https://raw.githubusercontent.com/Embedded-Focus/agent-circus/main/assets/agent_circus_logo.png" alt="AI Agents Circus" width="260">

# AI Agents Circus

*Run AI coding agents in Microsandbox micro-VMs with one configuration file.*

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/Embedded-Focus/agent-circus/blob/main/LICENSE)
[![CI](https://github.com/Embedded-Focus/agent-circus/actions/workflows/ci.yml/badge.svg)](https://github.com/Embedded-Focus/agent-circus/actions/workflows/ci.yml)
[![Security](https://github.com/Embedded-Focus/agent-circus/actions/workflows/security.yml/badge.svg)](https://github.com/Embedded-Focus/agent-circus/actions/workflows/security.yml)
[![Dependabot](https://img.shields.io/badge/dependabot-enabled-025e8c?logo=dependabot)](https://github.com/Embedded-Focus/agent-circus/security/dependabot)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Microsandbox](https://img.shields.io/badge/runtime-Microsandbox-0A7EA4)](https://microsandbox.dev/)
[![uv](https://img.shields.io/badge/uv-supported-DE5FE9)](https://docs.astral.sh/uv/)
[![Last commit](https://img.shields.io/github/last-commit/Embedded-Focus/agent-circus?logo=github)](https://github.com/Embedded-Focus/agent-circus/commits/main)
![Agents: Claude Code · Codex · OpenCode · Pi](https://img.shields.io/badge/agents-Claude%20Code%20%C2%B7%20Codex%20%C2%B7%20OpenCode%20%C2%B7%20Pi-lightgrey)

**[Getting Started](#getting-started)** ·
**[Features](#features)** ·
**[Documentation](docs/README.md)** ·
**[Agents](docs/agents.md)** ·
**[Configuration](docs/configuration.md)** ·
**[Networking](docs/networking.md)** ·
**[Troubleshooting](docs/operations.md#troubleshooting)**

<!-- Demo recording. Remove this comment line and the closing one after
recording assets/demo.gif, see assets/demo/README.md.
<br>
<img src="assets/demo.gif" alt="Terminal recording: agent-circus up boots the sandbox of a project, Pi adds tests in the sandbox, and git on the host shows the new test file" width="800">
-->

</div>

> [!NOTE]
> Looking for the Docker/Podman version? See the
> [`v1` branch](https://github.com/Embedded-Focus/agent-circus/tree/v1).

## Overview

agent-circus runs AI coding agents inside [Microsandbox](https://microsandbox.dev/)
(msb). Microsandbox starts each sandbox as a small virtual machine on your
Linux host. Each sandbox boots from an OCI image, the same image format that
Docker and Podman use. The image contains the agent harnesses and a Docker
engine. The Docker or Podman installation on your host only builds the
sandbox image. It never runs agent workloads.

## Getting Started

This section takes you from a Linux host to an agent session in the
sandbox of your project. A sandbox is the micro-VM that agent-circus
runs for one project.

### Requirements

You need these on the host:

- Linux with KVM, the virtual machine feature of the Linux kernel
- Read and write access to `/dev/kvm` for your account
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Podman or Docker to build the sandbox image (agent-circus uses
  Podman by default)
- About 7 GB of free disk space for the first image build

On Debian and Ubuntu, `/dev/kvm` belongs to the `kvm` group. A local
desktop session often has access without the group, but an SSH session
does not. If your account is not in the group, add it, then log out and
log in again:

``` shell
sudo usermod -aG kvm $USER
```

You do not need a separate msb installation. The `microsandbox` Python
package bundles the `msb` binary, and agent-circus finds it there. Git
on the host is optional, but some workflows need it.

### Start a Sandbox

Go to your project directory and boot the sandbox. The project does
not need a configuration file.

``` shell
cd ~/src/demo
uvx agent-circus up --build
```

`uvx` is part of uv. It downloads agent-circus and runs it without a
permanent installation. If you build with Docker instead of Podman, add
`--engine docker`.

The first `up --build` builds the sandbox image on the host and imports
it into the msb image cache. This takes a few minutes, for example about
4 minutes on a host with 2 CPUs. Later boots reuse the image and take
about 2 seconds. When the sandbox runs, `up` ends with this line:

``` console
[INFO] Booting sandbox agents-demo from docker.io/library/msb-agents:26...
✓ Project demo is running. Start an agent with: agent-circus exec
```

The project name `demo` comes from the name of the project directory.
Then start Pi, the default agent harness. A harness is the CLI tool
that drives an agent.

``` shell
uvx agent-circus exec
```

The agent works in the same path as on the host, in this example
`/home/user/src/demo`. Your project files stay on the host, and you see
the changes of the agent there at once.

For a permanent `agent-circus` command, install it with
`uv tool install agent-circus`. Both ways manage the same sandboxes.
This section uses `uvx`. The pages in `docs/` write `agent-circus`
for both ways.

### Connect Pi to a Model Provider

Pi needs a model provider before it can answer. agent-circus does not
select one for you. Configure Pi on the host, as the
[Pi documentation](https://pi.dev/) describes. agent-circus then brings
this configuration into the sandbox:

- It copies `~/.pi/agent/settings.json` and `~/.pi/agent/models.json`
  from the host into the sandbox before each `up` and `exec`. The copy
  goes one way. Changes in the sandbox do not reach the host.
- If your provider needs an API key, list the variable under
  `env_passthrough` in `.agent-circus/config.toml` in your project.
  agent-circus reads the value from your shell at each command and
  does not store it in the sandbox.

``` toml
env_passthrough = ["OPENAI_API_KEY"]
```

For more about API keys, see [Secrets](docs/configuration.md#secrets). To use Claude Code,
Codex, or OpenCode instead of Pi, see [Running Agents](docs/agents.md#running-agents).

### Stop and Remove the Sandbox

``` shell
uvx agent-circus stop
uvx agent-circus start
uvx agent-circus rm -f
```

`stop` shuts the sandbox down and keeps its state. `start` boots it
again. `rm -f` removes the sandbox. Your project files stay on the host
in all three cases.

### Find Problems

If something does not work, run `uvx agent-circus doctor` in the project
directory. It checks the host, the configuration, and the sandbox, and
it changes nothing. Each check that fails or warns shows a remedy.

### Next Steps

- To run several agents, or to connect an editor, read
  [Running Agents](docs/agents.md#running-agents).
- To change the sandbox, read [Configuration](docs/configuration.md#configuration).
- Docker inside the sandbox is off by default. To turn it on, read
  [Docker and Disks](docs/configuration.md#docker-and-disks).
- If a command fails, read [Troubleshooting](docs/operations.md#troubleshooting).

## Features

- Each project runs in its own sandbox, a small virtual machine with its
  own Linux kernel.
- A project needs no configuration file, and the defaults are safe. One
  short TOML file changes what your project needs.
- Pi, OpenCode, Claude Code, and Codex come preinstalled. agent-circus
  brings their configuration from your host into the sandbox.
- Editors connect to the agents through the Agent Client Protocol (ACP).
- Hooks, daemons, and an optional Docker engine prepare the sandbox for
  your project.
- One proxy serves the web services of all sandboxes, with a dashboard
  and a shell in the browser.
- Git worktrees, commit signing, and SSH agent forwarding work in the
  sandbox.
- `doctor`, `logs`, and execution traces help you find problems.

<!-- Screenshots. Remove this comment line and the closing one after
taking the screenshots, see assets/demo/README.md.
<table>
  <tr>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="assets/dashboard-dark.png">
        <img src="assets/dashboard-light.png" alt="Dashboard of the central proxy with three projects, their state, daemons, and traffic">
      </picture>
    </td>
    <td width="50%">
      <img src="assets/editor-acp.png" alt="Emacs with a project file on the left and an agent session over ACP on the right">
    </td>
  </tr>
  <tr>
    <td align="center">The dashboard shows all sandboxes and their services.</td>
    <td align="center">Editors connect to the agent in the sandbox over ACP.</td>
  </tr>
</table>
-->

For the full list with links to the details, read
[Features](docs/README.md#features).

## Documentation

The full documentation is in the [docs](docs/README.md) folder:

- [Basics](docs/basics.md): installation options, how agent-circus works,
  the sandbox image, and the lifecycle of a sandbox
- [Agents and Editors](docs/agents.md): harnesses, skills, ACP sessions,
  the setup of editors, and execution traces
- [Configuration and Project Setup](docs/configuration.md): configuration
  files and keys, variables, secrets, hooks, and Docker in the sandbox
- [Networking and Services](docs/networking.md): port forwarding, daemons,
  the central proxy with its dashboard, host entries, and CA certificates
- [Git and SSH](docs/git-and-ssh.md): git worktrees, git configuration, and
  SSH agent forwarding
- [Operations and Troubleshooting](docs/operations.md): logs, `doctor`,
  known problems, and limitations
- [Migrating from 1.x](MIGRATING.md): move a project from agent-circus
  1.x to 2.x

## Development

To work on agent-circus itself, read [ARCHITECTURE.md](ARCHITECTURE.md)
for the design and [AGENTS.md](AGENTS.md) for the working rules. To
install agent-circus from a checkout, read
[Installing from a Checkout](docs/basics.md#installing-from-a-checkout).

## License

agent-circus uses the MIT license. See [LICENSE](LICENSE).
