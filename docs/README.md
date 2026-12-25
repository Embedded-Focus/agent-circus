# agent-circus Documentation

These pages describe agent-circus in detail. To install agent-circus
and start your first sandbox, read
[Getting Started](../README.md#getting-started) first.

- [Basics](basics.md): installation options, how agent-circus works,
  the sandbox image, and the lifecycle of a sandbox
- [Harnesses](harnesses.md): harness definitions, version pins, and
  writing your own
- [Agents and Editors](agents.md): running agents, skills, ACP sessions,
  the setup of editors, and execution traces
- [Integrations](integrations.md): project setup for Plannotator with Pi,
  OpenCode, and Vibe CLI (experimental)
- [Configuration and Project Setup](configuration.md): configuration
  files and keys, variables, secrets, hooks, and Docker in the sandbox
- [Networking and Services](networking.md): port forwarding, daemons,
  the central proxy with its dashboard, host entries, and CA certificates
- [Git and SSH](git-and-ssh.md): git worktrees, git configuration, and
  SSH agent forwarding
- [Operations and Troubleshooting](operations.md): images and disk use,
  logs, `doctor`, known problems, and limitations
- [Known Issues](known-issues.md): open problems of agent-circus and
  msb, with workarounds
- [Migrating](../MIGRATING.md): move a project from agent-circus 1.x
  or 2.x to 3.0
- [Future Work](future-work.md): ideas for later releases

## Features

agent-circus does more than run one agent in one sandbox. Each entry
below links to the section that explains it.

### Isolation

- Each project runs in [its own sandbox](basics.md#how-it-works), a small virtual
  machine with its own Linux kernel.
- agent-circus pulls a [published base image](basics.md#images) and
  installs the harnesses on your machine. No container engine runs on
  the host, and agent code never runs outside the sandbox.
- Directories that agent-circus mounts read-only, for example your
  [user and system skills](agents.md#skills), stay read-only. This is also true
  for agents that run as root in the sandbox.
- API keys [never go into the image](configuration.md#secrets). agent-circus reads them
  from your shell at each command and does not store them in the sandbox.
- agent-circus [does not take over the sandbox of another
  workspace](basics.md#lifecycle). It reports a moved workspace, or a second
  workspace with the same project name, as a conflict.

### Simple Configuration with Safe Defaults

- A project [needs no configuration file](../README.md#getting-started). The project
  name comes from the directory name, and all other values have defaults.
- When you need changes, you write [one short TOML file](configuration.md#configuration)
  in the project. A second file holds your own defaults for all projects.
- The [defaults are safe](configuration.md#configuration-reference). Docker in the
  sandbox, hooks, daemons, and the browser shell are off until you turn
  them on. A forwarded port listens only on `127.0.0.1` of the host.
- agent-circus [stops with an error on an unknown key](configuration.md#configuration),
  so a typing error in the configuration does not go unnoticed.

### Agents and Editors

- Pi, OpenCode, Claude Code, Codex, and Mistral Vibe are [installed from
  definitions](agents.md#running-agents); you select them and pin their
  [versions](harnesses.md#selection-and-version-pins).
- agent-circus [brings your host login and harness
  configuration](agents.md#running-agents) into the sandbox. It mounts the
  directories of Claude Code, Codex, and Mistral Vibe, and it copies the
  files of Pi and OpenCode.
- Editors connect to the agents through the [Agent Client
  Protocol](agents.md#setting-up-editors-to-work-with-acp) (ACP), and the sandbox
  boundary stays in place. The README shows the setup for Emacs.
- Agents see the [skills](agents.md#skills) of the project, your user skills, and
  system skills. A skill is a folder of instructions that an agent loads
  when it needs them. You manage system skills with `agent-circus skills`.
- agent-circus uses [open protocols](basics.md#open-protocols): ACP for editors,
  MCP for tools, and Agent Skills.

### Project Setup

- [Hooks](configuration.md#hooks) install and set up the tools of your project in the
  sandbox, so you do not need your own base image.
- You set fixed variables for the sandbox in
  [`[env]`](configuration.md#environment-variables). A value can refer to other variables
  of the sandbox, for example `$PATH`.
- [uv projects](configuration.md#python-virtual-environments-uv) work in the sandbox.
  agent-circus keeps the virtual environment on the sandbox disk, where
  its programs can run.
- [Docker in the sandbox](configuration.md#docker-and-disks) is optional. Its data can
  [survive the removal of the sandbox](configuration.md#persistent-docker-data).
- You can point the sandbox at [your own published base
  image](harnesses.md) (`[image] base`) and give
  [settings directly to msb](configuration.md#configuration-reference).

### Services and Network

- [Port forwarding](networking.md#port-forwarding) publishes a port of the sandbox on
  the host, for example the port of a dev server.
- [Daemons](networking.md#daemon-settings) are long-running processes in the sandbox,
  for example the [OpenCode web interface](networking.md#opencode-web-interface).
  agent-circus starts, stops, and restarts them, and shows their logs.
- The [central proxy](networking.md#central-proxy) serves the web daemons of all
  sandboxes on one host port, by name. It can run as a
  [systemd user service](networking.md#run-as-a-systemd-user-service).
- The proxy also serves a [dashboard](networking.md#dashboard) with the state,
  daemons, ports, and traffic of each project. If you turn it on, the
  dashboard opens a [shell in the browser](networking.md#browser-shell).
- agent-circus copies selected [entries of the host hosts
  file](networking.md#host-entries) into the sandbox, for example the names of a
  company VPN.
- The sandbox can [trust the certificate authorities of your
  host](networking.md#ca-certificates), for example the private CA of a company
  network.

### Git and SSH

- [Git worktrees](git-and-ssh.md#git-worktrees) work in the sandbox. A worktree is a
  second working directory of the same repository.
- Agents use your [git identity](git-and-ssh.md#git-configuration) and can sign commits
  with your SSH key.
- With [SSH agent forwarding](git-and-ssh.md#ssh-agent-forwarding), git in the sandbox
  uses the SSH keys of your host. No private key enters the sandbox.

### Operations

- `agent-circus ps` shows the [state of one project or of all
  projects](basics.md#lifecycle).
- `agent-circus logs` shows the [log output of the sandbox](operations.md#logs), with
  the source of each line.
- `agent-circus doctor` [checks the host, the configuration, and the
  sandbox](operations.md#doctor). It changes nothing.
- An [execution trace](agents.md#execution-traces) records the resource use of one
  agent session and metadata about its ACP traffic.
- `agent-circus msb` runs the [resolved msb binary](basics.md#version-information)
  with your arguments. See [Direct Engine Access](basics.md#direct-engine-access)
  for the internal sandbox names.

agent-circus also has limits. By default, the sandbox has open network
access (see [Networking](networking.md#networking)). For the other limits, read
[Limitations](operations.md#limitations).
