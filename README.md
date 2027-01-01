<div align="center">

<img src="https://raw.githubusercontent.com/Embedded-Focus/agent-circus/main/assets/agent_circus_logo.png" alt="AI Agents Circus" width="260">

# AI Agents Circus

*Run AI coding agents in Microsandbox micro-VMs with one configuration file.*

<p align="center">
  <a href="https://github.com/Embedded-Focus/agent-circus/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Embedded-Focus/agent-circus/ci.yml?style=for-the-badge&logo=github" alt="CI" height="28" /></a>
  <a href="https://github.com/Embedded-Focus/agent-circus/actions/workflows/security.yml"><img src="https://img.shields.io/github/actions/workflow/status/Embedded-Focus/agent-circus/security.yml?style=for-the-badge&logo=github" alt="Security" height="28" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg?style=for-the-badge" alt="License: MIT" height="28" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg?style=for-the-badge&logo=python" alt="Python 3.11+" height="28" /></a>
  <a href="https://github.com/Embedded-Focus/agent-circus/security/dependabot"><img src="https://img.shields.io/badge/dependabot-enabled-025e8c.svg?style=for-the-badge&logo=dependabot" alt="Dependabot" height="28" /></a>
  <a href="https://microsandbox.dev/"><img src="https://img.shields.io/badge/runtime-Microsandbox-0A7EA4.svg?style=for-the-badge" alt="Microsandbox" height="28" /></a>
  <a href="https://docs.astral.sh/uv/"><img src="https://img.shields.io/badge/uv-supported-DE5FE9.svg?style=for-the-badge" alt="uv" height="28" /></a>
  <a href="https://github.com/Embedded-Focus/agent-circus/commits/main"><img src="https://img.shields.io/github/last-commit/Embedded-Focus/agent-circus?style=for-the-badge&logo=github" alt="Last commit" height="28" /></a>
</p>

**[Features](#features)** ·
**[Getting Started](#getting-started)** ·
**[Documentation](docs/README.md)** ·
**[Agents](docs/agents.md)** ·
**[Configuration](docs/configuration.md)** ·
**[Networking](docs/networking.md)** ·
**[Troubleshooting](docs/operations.md#troubleshooting)**

<br>
<img src="assets/demo.gif" alt="Terminal recording: agent-circus up boots the sandbox of a project, Pi adds tests in the sandbox, and the new test file appears on the host" width="800">
<br>
<sub>agent-circus boots sandboxes for projects in about 2 seconds. Pi writes tests inside the sandbox, and the new test file appears on the host. The wait for the agent is cut.</sub>

</div>

## Overview

Coding agents run shell commands with the rights of your user account.
agent-circus gives each project its own small virtual machine. You choose
what goes in: the project, your agent login, and the folders and keys you
want to share.

The virtual machines come from [Microsandbox](https://microsandbox.dev/)
(msb), which runs them on your Linux host. Each sandbox boots from an OCI
image, the same image format that Docker and Podman use. agent-circus
downloads a published base image, installs the agent harnesses on your
machine, and composes both into the image of the sandbox. No container
engine runs on your host.

agent-circus 3 builds on Microsandbox. Version 1 ran the agents in
Docker or Podman containers. To move a project from version 1 or 2, read
[Migrating](MIGRATING.md). Version 1 stays on the
[`v1` branch](https://github.com/Embedded-Focus/agent-circus/tree/v1)
and gets security updates only. Version 2 stays on the
[`v2` branch](https://github.com/Embedded-Focus/agent-circus/tree/v2)
and gets fixes only.

## Features

- Each project runs in its own sandbox, a small virtual machine with its
  own Linux kernel.
- Pi, OpenCode, Claude Code, Codex, and Mistral Vibe are installed on
  demand, with your login and configuration from the host.
- Safe defaults work without a configuration file. One short TOML file
  adds what your project needs.
- Editors connect to the agents through the Agent Client Protocol (ACP).
- A dashboard in the browser shows all sandboxes, their services, and a
  shell.
- Git worktrees, commit signing, and SSH agent forwarding work in the
  sandbox.

<table>
  <tr>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="assets/dashboard-dark.png">
        <img src="assets/dashboard-light.png" alt="Dashboard of the central proxy with three projects, their state, daemons, and traffic">
      </picture>
    </td>
    <td width="50%">
      <img src="assets/editor-acp.png" alt="Emacs with three agent sessions over ACP side by side: Pi, Claude, and Codex">
    </td>
  </tr>
  <tr>
    <td align="center">The dashboard shows all sandboxes and their details.</td>
    <td align="center">Editors connect to the agents in the sandbox over ACP.</td>
  </tr>
</table>

For the full list with links to the details, read
[Features](docs/README.md#features).

## Getting Started

This section takes you from a Linux host to an agent session in the
sandbox of your project. A sandbox is the micro-VM that agent-circus
runs for one project.

### Requirements

You need these on the host:

- Linux with KVM, the virtual machine feature of the Linux kernel
- Read and write access to `/dev/kvm` for your account
- About 7 GB of free disk space for the base image and the harness
  layers

You do not need Podman or Docker. agent-circus pulls the base image
from the registry itself and talks to msb directly.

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

### Install agent-circus

Run the install script:

``` shell
curl -fsSL https://agent-circus.dev/install.sh | sh
```

The script installs these programs in your home directory:

- [uv](https://docs.astral.sh/uv/), a Python package manager, if you do
  not have it. The script uses the official installer of uv, which also
  adds uv to the `PATH` in your shell profile.
- Python, if uv finds no version 3.11 or later.
- agent-circus and the Python packages that it needs, from
  [PyPI](https://pypi.org/project/agent-circus/).

The script does not use `sudo`, and it installs no system packages. At
the end, it tells you if your account cannot use `/dev/kvm`. You can
[read the script](site/install.sh) before you run it.

If your shell does not find `agent-circus` afterwards, open a new
terminal. To update agent-circus, run the script again. To remove it, see
[Removing agent-circus](docs/basics.md#removing-agent-circus).

If you already have uv, you do not need the script. Install the command
with `uv tool install agent-circus`, or write `uvx agent-circus` instead
of `agent-circus` to run it without a permanent installation. All ways
manage the same sandboxes.

To try features that are not released yet, see
[Installing the Development Version](docs/basics.md#installing-the-development-version).

### Start a Sandbox

Go to your project directory and boot the sandbox. The project does
not need a configuration file.

``` shell
cd ~/src/demo
agent-circus up
```

The first `up` downloads the base image, installs the five default
harnesses in a short-lived installer sandbox, and composes the sandbox
image. This takes about a minute. Later boots reuse the cached layers
and take about 2 seconds. When the sandbox runs, `up` ends with this
line:

``` console
[INFO] Booting sandbox agents-demo from localhost/agent-circus:3f9a1c2b7d4e...
✓ Project demo is running. Start an agent with: agent-circus exec
```

The project name `demo` comes from the name of the project directory.
Run `agent-circus init` to write `.agent-circus/config.toml`. The
file fixes the project name and holds commented-out samples for other
settings. The sandbox keeps its name when you rename the directory.

Then start Pi, the default agent harness. A harness is the CLI tool
that drives an agent.

``` shell
agent-circus exec
```

The agent works in the same path as on the host, in this example
`/home/user/src/demo`. Your project files stay on the host, and you see
the changes of the agent there at once.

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
agent-circus stop
agent-circus start
agent-circus rm -f
```

`stop` shuts the sandbox down and keeps its state. `start` boots it
again. `rm -f` removes the sandbox. Your project files stay on the host
in all three cases.

### Find Problems

If something does not work, run `agent-circus doctor` in the project
directory. It checks the host, the configuration, and the sandbox, and
it changes nothing. Each check that fails or warns shows a remedy.

### Next Steps

- To run several agents, or to connect an editor, read
  [Running Agents](docs/agents.md#running-agents).
- To change the sandbox, read [Configuration](docs/configuration.md#configuration).
- Docker inside the sandbox is off by default. To turn it on, read
  [Docker and Disks](docs/configuration.md#docker-and-disks).
- If a command fails, read [Troubleshooting](docs/operations.md#troubleshooting).

## Documentation

The full documentation is in the [docs](docs/README.md) folder:

- [Basics](docs/basics.md): installation options, how agent-circus works,
  the sandbox image, and the lifecycle of a sandbox
- [Harnesses](docs/harnesses.md): harness definitions, version pins, and
  writing your own
- [Agents and Editors](docs/agents.md): running agents, skills, ACP
  sessions, the setup of editors, and execution traces
- [Integrations](docs/integrations.md): project setup for Plannotator with Pi
  and OpenCode
- [Configuration and Project Setup](docs/configuration.md): configuration
  files and keys, variables, secrets, hooks, and Docker in the sandbox
- [Networking and Services](docs/networking.md): port forwarding, daemons,
  the central proxy with its dashboard, host entries, and CA certificates
- [Git and SSH](docs/git-and-ssh.md): git worktrees, git configuration, and
  SSH agent forwarding
- [Operations and Troubleshooting](docs/operations.md): images and disk
  use, logs, `doctor`, known problems, and limitations
- [Migrating](MIGRATING.md): move a project from agent-circus 1.x or
  2.x to 3.0
- [Future Work](docs/future-work.md): ideas for later releases

## Development

To work on agent-circus itself, read [ARCHITECTURE.md](ARCHITECTURE.md)
for the design and [AGENTS.md](AGENTS.md) for the working rules. To
install agent-circus from a checkout, read
[Installing from a Checkout](docs/basics.md#installing-from-a-checkout).

## License

agent-circus uses the MIT license. See [LICENSE](LICENSE).
