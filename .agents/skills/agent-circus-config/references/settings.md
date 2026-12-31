# Common Settings of agent-circus

Each example is a complete, valid file. Combine only the parts that the project needs. For all other settings, read the [configuration reference](https://github.com/Embedded-Focus/agent-circus/blob/main/docs/configuration.md#configuration-reference).

## Project Name

The name identifies the sandbox. The default is the name of the project folder.

``` toml
[project]
name = "sensor-tools"
```

- Use lowercase letters, digits, and hyphens, at most 56 characters.
- Use the name of the project folder on the host. A different name creates a second sandbox.
- If you do not know the name of the folder on the host, leave the entry out.

## Agents

A harness is the program that drives an agent. `enabled` replaces the default list, so name every harness that the user wants.

``` toml
[harnesses]
enabled = ["pi", "claude-code"]

[agent]
command = ["claude"]
```

`command` is the program that `agent-circus exec` starts when the user gives no command. Its harness must be in `enabled`. The default is `pi`. If `pi` is not in `enabled`, set `command`.

| Harness | Command | Installed by default |
|---|---|---|
| `pi` | `pi` | Yes |
| `opencode` | `opencode` | Yes |
| `claude-code` | `claude` | Yes |
| `codex` | `codex` | Yes |
| `mistral-vibe` | `vibe` | Yes |
| `hermes` | `hermes` | No |
| `maki` | `maki` | No |

Hermes needs more settings. Read [Hermes Agent](https://github.com/Embedded-Focus/agent-circus/blob/main/docs/agents.md#hermes-agent) first.

## Memory, CPUs, and Disks

``` toml
[msb.sandbox]
memory = "8G"
cpus = 4
root_disk = "16G"
docker_disk = "20G"
docker_disk_persist = true
```

- `memory` and the disks are text with a unit, for example `"8G"`. agent-circus does not find a wrong size before the sandbox starts, so make sure that the format is correct.
- `cpus` is a number without quotes.
- `root_disk` holds installed packages. The default is 4 GB. Increase it for large toolchains.
- `docker_disk` turns Docker on. Without it, every `docker` command in the sandbox fails.
- `docker_disk_persist` keeps images and containers when the user removes the sandbox. It needs `docker_disk`.

## API Keys and Variables

``` toml
env_passthrough = ["OPENAI_API_KEY", "re:^NPM_TOKEN$"]

[env]
LOG_LEVEL = "debug"
```

- `env_passthrough` contains names of variables on the host. agent-circus reads the values at each command.
- If a plain name is not set on the host, every command fails. Tell the user which variables to set.
- For an optional variable, use a pattern for exactly this name, as for `NPM_TOKEN` above.
- Claude Code and Codex use the login from the host. They usually need no key. Pi and OpenCode need the key of their model provider.
- `[env]` contains fixed values without secrets. A `$` in a value refers to a variable in the sandbox. Write `$$` for a dollar sign.
- Names must not start with `MSB_`.

## Packages and Setup

A hook is a script that sets up the project in the sandbox. It runs as root in the project folder.

``` toml
[hooks]
provision = """
set -eu
apt-get update
apt-get install -y --no-install-recommends postgresql-client shellcheck
"""
startup = "uv sync"
```

- `provision` runs once for each sandbox, and again when the script changes. Use it to install software.
- `startup` runs at each start of the sandbox. Use it to prepare the project, for example `docker compose up -d`. Docker is ready at this time.
- Start a script of more than one line with `set -eu`. Without it, the script continues after an error.
- Make sure that `provision` can run more than one time without damage.
- Make sure that each Debian package exists. Do not guess a package name.
- If a download depends on the processor, support `x86_64` and `aarch64`.
- Do not start a long-running program in a hook. Use a daemon.

## Daemons

A daemon is a long-running program that agent-circus starts with the sandbox, for example a dev server.

``` toml
[[daemons]]
name = "web"
command = ["npm", "run", "dev"]
port = 3000
```

- `command` is a list. No shell reads it. For shell syntax, use `["sh", "-c", "..."]`.
- If the daemon has a `port`, the user opens it through the proxy. `agent-circus proxy` starts the proxy, and `agent-circus urls` shows the address. The daemon needs no port forward.
- Do not use port 7780. agent-circus reserves it.

## Port Forwards

Use a port forward for a program that is not a daemon, or if a client needs a fixed port on the host.

``` toml
[[port_forwards]]
guest_port = 5432
host_port = 15432
```

- The port is available on `127.0.0.1` of the host only.
- The program in the sandbox must listen on `0.0.0.0`, not on `127.0.0.1`.

## Shared Folders

``` toml
[[additional_dirs]]
path = "/home/user/shared-libs"
readonly = true
```

- `path` is an absolute path on the host. `~` does not work.
- The folder appears at `/workspaces/shared-libs` in the sandbox. Set `name` for a different name.

## Hidden Files

``` toml
shadow = [".env"]
```

- The agents see an empty file. The file on the host does not change.
- The path is relative to the project root, and the file must exist.
- Programs in the sandbox also see the empty file. If the project reads its settings from `.env`, use `env_passthrough` for the values that it needs.

## SSH and Git

These settings belong in the personal file `~/.config/agent-circus/config.toml`.

``` toml
[ssh]

[git]
signing_key_path = "~/.ssh/id_ed25519.pub"
```

- `[ssh]` gives the sandbox access to the SSH agent of the host. The agents can then use the keys, but they cannot read them.
- `[git]` copies the Git configuration of the host into the sandbox. If this file contains secrets, for example tokens in addresses, the agents can read them.
- To let the agents sign commits, set `signing_key_path` to the public key and add `[ssh]`. The Git configuration of the host must contain `gpg.format = ssh`.
