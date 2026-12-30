# Configuration and Project Setup

This page describes the configuration files and all configuration keys. It also describes variables, secrets, hooks, and Docker in the sandbox.

## Configuration

agent-circus reads `.agent-circus/config.toml` in your project and
`~/.config/agent-circus/config.toml` (`$XDG_CONFIG_HOME` respected).
The two files merge key by key: tables merge recursively and the
project value wins; arrays (for example `[[daemons]]` or
`env_passthrough`) are replaced as a whole by the project value.

`agent-circus init` writes a starter `.agent-circus/config.toml` in
the project. Only `[project] name` is active. The other keys are
commented-out samples. Pass `--force` to replace an existing file.

``` shell
agent-circus init
```

A coding agent can also write this file for you. The
`agent-circus-config` skill explains the configuration to the agent. The
first command makes the skill available in all sandboxes. The second
command installs it for the agents on your host and needs Node.js:

``` shell
agent-circus skills add Embedded-Focus/agent-circus --skill agent-circus-config -y
npx skills add Embedded-Focus/agent-circus --skill agent-circus-config
```

Then describe what your project needs, for example "Configure
agent-circus for this project. I use Codex, and the tests need Docker."
Read the file before you start a sandbox with it, because it decides
what the agents can access.

agent-circus applies its own `[msb]` table, plus the top-level tables
`[project]`, `[image]`, `[agent]`, `[tracing]`, `[skills]`,
`[[daemons]]`, `[[data_stores]]`, `[hooks]`, `[env]`, `logging`,
`env_passthrough`, `additional_dirs`, `git`, `ssh`, `hosts`,
`port_forwards`, and `shadow`. Known 1.x keys log a warning; any other
unknown key stops the command with an error.

agent-circus logs to stderr. Set the level and an optional log file either on
the command line or in the config; the command line wins.

``` shell
agent-circus --log-level DEBUG --log-file /tmp/agent-circus.log exec --acp --
```

``` toml
[logging]
level = "DEBUG"
file = "/tmp/agent-circus.log"
```

In ACP mode (`agent-circus exec --acp`), agent-circus never writes logs to
stderr — editors report stderr output from the agent process as API
errors (see [ACP Sessions](agents.md#acp-sessions)). Logs then go to the log file
only; when no log file is configured, `/tmp/agent-circus-acp.log` is
used.

## Configuration Reference

Tables merge key by key with the project file winning; arrays are
replaced as a whole (see [Configuration](#configuration)).

The `[[additional_dirs]]` array mounts extra host directories into the
sandbox under `/workspaces/<name>`, next to the project at `/workspace`.
The fields: `path` is required, `readonly` defaults to
false, and `name` defaults to the basename of `path`.

``` toml
[[additional_dirs]]
path = "/home/user/shared-libs"
readonly = true

[[additional_dirs]]
path = "/home/user/other-project"
# name defaults to the basename of path
name = "other-project"
```

``` toml
env_passthrough = ["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]

[project]
# name = "personal-learning"           # default: the sanitized workspace
                                        # directory name; must already be
                                        # canonical (lowercase letters,
                                        # digits, hyphens, at most 56
                                        # characters); see "How It Works"

[env]                                  # non-secret variables; see
                                       # "Environment Variables"
# GCX_KEYCHAIN = "off"

[msb]
# binary = "/usr/local/bin/msb"        # default: MSB_PATH (which must name
                                        # the same file if both are set),
                                        # then the bundled msb binary, then
                                        # msb on PATH

[image]
base = "ghcr.io/embedded-focus/agent-circus-base:1"  # the published base
                                        # image; see "Images" in Basics
# pull = "missing"                      # when to check the registry for a
                                        # new base: missing (default),
                                        # always, or never; up and build can
                                        # override it with --pull

[harnesses]
# enabled = ["pi", "opencode", "claude-code", "codex",
#            "mistral-vibe"]      # default: these five harnesses;
                                  # hermes is available but not a
                                  # default; see "Harnesses"

[harnesses.codex.versions]
# codex = "0.176.0"                     # pin a version key of the harness
                                        # definition; "latest" is allowed

# [harnesses.myagent.settings]
# model = "my-model"                    # values for settings the harness
                                        # declares; see "Harness Settings"

[harnesses.installer]
# memory = "4G"                         # memory of the installer sandbox
# cpus = 2                              # CPUs of the installer sandbox
# root_disk = "16G"                     # root disk of the installer sandbox;
                                        # must not be flat: (msb cannot boot
                                        # loaded images with flat: roots)

[msb.sandbox]
memory = "4G"
# cpus = 2                              # default: 1
# init = "auto"                         # "none" only for images without an
                                        # init; or an absolute init path.
                                        # Applies at sandbox creation only.
# stop_timeout = 45                     # seconds to wait for a clean stop
# docker_stop_timeout = 20              # seconds dockerd may take to stop
                                        # containers at shutdown
# root_disk = "16G"                     # root disk size; flat: root disks do
                                        # not boot images that agent-circus
                                        # loads (see "Docker and Disks")
# docker_disk = "10G"                   # docker opt-in: dedicated ext4 disk
                                        # for /var/lib/docker; unset = no docker
# docker_disk_persist = false           # keep docker data in a named volume
                                        # that survives rm/destroy

[msb.mounts]
"." = "/workspace"                     # required: the guest project root is
                                       # fixed at /workspace; more mounts:
                                       # "/data" = "/data:ro"

[msb.network]
mode = "public,private"                # default; unrestricted network access
# trust_host_cas = false              # trust the host's CAs; see
                                       # "CA Certificates"

# shadow = [".env", ".env.local"]      # hide these project files in the
                                       # sandbox; see "Shadowed Files"

[skills]                            # user config only
# store = "~/.local/share/agent-circus/system-skills"  # system skill store;
                                       # see "System skills"

[[port_forwards]]                       # publish a guest port on the host
guest_port = 8000                       # or container_port
# host_port = 8000                      # default: guest_port
# host = "127.0.0.1"                    # default: loopback only
# protocol = "tcp"                      # or "udp"

[agent]
command = ["pi"]                       # default exec target
# workdir = "/workspace"               # default; host path with git.worktree_mirror

[[daemons]]                         # a supervised process; see "Daemons"
name = "opencode-web"                   # lowercase letters, digits and "-"
command = ["opencode", "serve", "--hostname", "0.0.0.0", "--port", "4096"]
# autostart = true                      # start on every boot
# port = 4096                           # wait for it; show the URL
# workdir = "/workspace"                # default: [agent] workdir
# env = { KEY = "value" }               # extra variables
# env_passthrough = ["OPENAI_API_KEY"]  # host variables for this daemon

[[data_stores]]                     # persistent named disk volume; see "Data Stores"
name = "hermes-home"                   # lowercase letters, digits and "-"
mount_path = "/var/lib/hermes"         # normalized absolute guest path
size = "10G"                           # at least 1G

[hooks]                             # project setup scripts; see "Hooks"
provision = "apt-get update && apt-get install -y ripgrep"  # once per
                                        # sandbox and after each change

[hooks.startup]                     # table form: once per boot
script = "uv sync"                      # or: file = "path/to/script.sh"
# required = false                      # default: true for provision
# timeout = 300                         # seconds; default: no timeout
# workdir = "/workspace"                # default: [agent] workdir
# env = { KEY = "value" }               # extra variables
# env_passthrough = ["NPM_TOKEN"]       # host variables for this hook

[ssh]                                  # forward the host SSH agent; see
                                       # "SSH Agent Forwarding"
# config_path = "~/.ssh/config"        # copied to /root/.ssh/config
# known_hosts_path = "~/.ssh/known_hosts"  # copied to /root/.ssh/known_hosts

[hosts]                                # forward host hosts-file entries; see
                                       # "Host Entries"
patterns = []                          # globs or re:-prefixed regexes
# file = "/etc/hosts"                  # hosts file to read

[git]                                  # forward the host git config; see
                                       # "Git Configuration"
# config_path = "~/.gitconfig"         # default: ~/.gitconfig, then
                                       # $XDG_CONFIG_HOME/git/config
# signing_key_path = "~/.ssh/id_ed25519.pub"  # SSH public key
# worktree_mirror = true               # default; see "Git Worktrees"

[uv]                                   # uv project environment; see
                                       # "Python Virtual Environments (uv)"
# project_environment = true           # default; set UV_PROJECT_ENVIRONMENT
                                       # in the sandbox
```

All fields are optional. The values above are the defaults. The
`[[daemons]]` and `[hooks]` entries are examples; there are no
daemons and no hooks by default.

## Harness Settings

Set values for settings that a harness declares in
`[harnesses.<name>.settings]`. `<name>` is the harness name:

``` toml
[harnesses.hermes.settings]
model = "my-model"
public_url = "https://box.example.ts.net:8443"
```

The built-in `hermes` harness is available but not a default. To use it,
add `hermes` to `[harnesses] enabled`.

A setting with `host_env` in the harness definition is a secret. Do not
set it in a configuration file; set the host variable that the harness
names instead, in every shell that starts the sandbox. A change needs
`agent-circus stop` and `agent-circus up`. See
[Harness Settings](harnesses.md#harness-settings) in Harnesses for the
declaration format, the hook variables, and the startup hook log rule.

## Environment Variables

Set fixed, non-secret variables for the sandbox in the `[env]` table:

``` toml
[env]
GCX_KEYCHAIN = "off"
GOPROXY = "https://proxy.corp.internal/go,direct"
```

agent-circus applies the variables at these times:

- when it creates the sandbox, so the services of the image (for
  example the Docker engine) see them;
- at every `agent-circus exec`, so a running sandbox gets a changed value
  at the next command, without a new sandbox;
- at every hook run and in the environment file of every daemon (see
  [Hooks](#hooks) and [Daemons](networking.md#daemon-settings)).

A service of the image keeps the value that it had when the sandbox was
created. To change such a value, re-create the sandbox
(`agent-circus rm -f && agent-circus up`).

When a variable is set in more than one place, the later source in this
list wins:

1. `[env]`
2. `env_passthrough` (top level)
3. `env_passthrough` and `env` of a hook or daemon
4. `agent-circus exec -e KEY=VALUE`

### Dollar References

Values that contain `$` are guest shell words: agent-circus expands the
references inside the sandbox, against the sandbox's own environment
(the same behavior as the guest shell):

``` toml
[env]
PATH = "$PATH:/home/node/.local/bin"
```

The rules:

- Full shell semantics apply inside double quotes: `${VAR}` works, and
  `$(command)` or backticks run a command in the guest. Keep that in
  mind for values you did not write yourself.
- `$$` gives a literal `$`, so `COST = "5$$"` becomes `5$`.
- A reference to an unset variable expands to an empty string (POSIX
  behavior). agent-circus does not detect typos.
- References resolve against the sandbox environment, not against other
  `[env]` values. `$OTHER` does not read a variable defined in the same
  table.
- Values from `env_passthrough` never expand: a host secret keeps its
  `$` characters as they are.
- msb fixes the sandbox environment at creation and passes values
  literally there, so values with `$` are not applied at creation time.
  They take effect when agent-circus runs commands: `exec`, hooks, and
  daemons. A service of the image that starts at boot reads the raw
  value.

Variable names must not start with `MSB_`. msb reserves this prefix
and rejects such variables, so agent-circus stops with an error.

Do not put secrets in `[env]`: `config.toml` is often in Git. Use
`env_passthrough` (see [Secrets](#secrets)).

## Secrets

API keys never go into the image. agent-circus passes them per command with
`--env KEY=VALUE`, or you list them once under `env_passthrough`:

``` shell
agent-circus exec -e OPENAI_API_KEY=sk-... -- pi
```

Claude Code and Codex usually need no API key variable: their credentials
live in the host config directories that agent-circus bind-mounts into the
sandbox (see [Running Agents](agents.md#running-agents)). `env_passthrough` is the
way to authenticate Pi and OpenCode, or to override the mounted
credentials for a single command.

agent-circus reads the variables under `env_passthrough` from your host shell
at every command. Entries are patterns: a plain name
must exist, or the command fails before msb starts. A glob (`LG_*`) or a
regex with the `re:` prefix (`re:^LG_`, matched case-insensitively) expands
to every matching variable that is set. Log output never contains secret
values.

The variables are not stored in the sandbox. Each command gets them from
the shell that starts it, for example the shell of `agent-circus proxy
--shell` for browser shells. To make a variable optional, use a regex
that matches only its name: agent-circus then skips it when it is unset.

``` toml
env_passthrough = ["re:^LG_", "re:^ARTIFACTS_DIR$", "re:^DEBUG_BUILD$"]
```

For values that are not secret and do not change, use `[env]` instead.

Daemons are different: s6 starts them in the guest, not `agent-circus exec`,
so their variables must be stored in the guest. See
[Daemon Secrets](networking.md#daemon-secrets).

## Shadowed Files

The `shadow` key hides project files from agents in the sandbox. Each
entry is a path relative to the project root, and the file must already
exist below the project root on the host. In the sandbox, the guest
reads an empty file at the same path and cannot write to it. The file
on the host keeps its content.

``` toml
shadow = [".env", ".env.local"]
```

agent-circus covers the same host file at every mount that exposes it:
the project root at `/workspace`, the git worktree mirror, a custom
mount of a workspace subdirectory, and an `[[additional_dirs]]`
directory that contains the file. agent-circus rejects a path that is
absolute, leaves the project root (`..`), contains a symbolic link, or
names anything but a regular file. `agent-circus init --shadow .env`
writes the same list into a new project configuration; pass the option
once per file.

The mask protects against ordinary reads in the guest. An agent that
can change mounts in the guest, or that reads a copy or a hard link of
the file, can still get the original bytes. Keep real secrets out of
the workspace when that matters; `env_passthrough` passes them per
command.

Mounts are fixed when the sandbox is created. After you change the
`shadow` list, remove and re-create the sandbox
(`agent-circus rm -f && agent-circus up`). The commands that start or
enter a sandbox (`up`, `exec`, `start`, `daemon start`,
`daemon restart`, and a `proxy --shell` session) stop with an error
when the sandbox is missing a mask that the configuration asks for, or
when the sandbox still carries a mount that exposes a masked file
without its mask. `agent-circus doctor` reports the difference in the
`sandbox.shadow` check.

## Python Virtual Environments (uv)

A Python virtual environment on the workspace share cannot run its native
binaries inside the sandbox: the virtiofs mount denies execution, and
commands like `uv run ruff` fail with `Permission denied (os error 13)`.

To avoid this, agent-circus sets the `UV_PROJECT_ENVIRONMENT` variable in
the sandbox by default (see the
[uv documentation](https://docs.astral.sh/uv/concepts/projects/config/#project-environment-path)).
The variable points to a fixed path on the guest root filesystem:

``` text
UV_PROJECT_ENVIRONMENT=/root/venvs/workspace
```

The guest root filesystem can execute native binaries, so `uv sync` and
`uv run` work. The path is absolute, so uv creates the environment there
instead of the default `.venv` in the project directory. agent-circus
injects the variable at sandbox creation and passes it with every `exec`,
hook, and daemon, so all uv commands see it.

This fits the uv documentation's advice to use a fixed absolute path for
a single project in CI or Docker images: a sandbox with one workspace
project is exactly that case.

### Limitations and Opt-Out

The fixed path means every uv project in the sandbox shares one
environment. uv overwrites it on every sync: packages of another project
under `/workspace` (or under an `additional_dirs` mount) get uninstalled.
If you work on several projects in one sandbox, opt out:

``` toml
[uv]
project_environment = false
```

With the opt-out, uv uses its default per-project `.venv` again: every
project gets its own environment, but a venv on the workspace share
cannot execute native binaries in the sandbox (see above). If you want a
custom location instead, set `UV_PROJECT_ENVIRONMENT` in the `[env]`
table; it always wins over the injected default, and you do not need the
opt-out for that.

Changes to `[uv]` or to `UV_PROJECT_ENVIRONMENT` in `[env]` apply to new
sandboxes. Re-create a running sandbox (`agent-circus rm -f && agent-circus
up`) to apply them.

## Hooks

A hook is a shell script that agent-circus runs in the sandbox to set up
your project. Use hooks to install project software without building
your own image. There are two hooks:

| Hook | Runs | Typical use |
| --- | --- | --- |
| `provision` | Once per sandbox, and again when the script changes | Install packages and tools: `apt-get install`, `npm install -g`, downloads, `docker pull` |
| `startup` | Once per boot of the sandbox | Prepare the project: write tool configs, `docker compose up -d`, database migrations |

Both hooks run as root, in the agent workdir (`[agent] workdir`).
A long-running process does not belong in a hook. Make it a daemon (see
[Daemons](networking.md#daemon-settings)).

### Example: install and configure a CLI tool

This example installs the Grafana CLI `gcx` and configures it with a
server URL and a token from your host shell:

``` toml
env_passthrough = ["GRAFANA_*"]

[hooks]
provision = """
set -eu
GCX_VERSION=1.6.0
case "$(uname -m)" in
  x86_64)  arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
curl -fsSL "https://github.com/grafana/gcx/releases/download/v${GCX_VERSION}/gcx_${GCX_VERSION}_linux_${arch}.tar.gz" \
  | tar xz -C /usr/local/bin gcx
"""

startup = """
set -eu
: "${GRAFANA_SERVER:?GRAFANA_SERVER is required}"
: "${GRAFANA_TOKEN:?GRAFANA_TOKEN is required}"
gcx config set stacks.default.grafana.server "${GRAFANA_SERVER}"
gcx config set stacks.default.grafana.token "${GRAFANA_TOKEN}"
gcx config set contexts.default.stack default
gcx config set stacks.default.grafana.org-id 1
"""
```

- `provision` installs `gcx` once. The binary stays in the sandbox across
  `stop` and `start`.
- If you change `GCX_VERSION`, the script changes, and the next
  `agent-circus up` runs `provision` again.
- `startup` writes the configuration on every boot, so a new token in
  your host shell reaches the sandbox at the next start.
- The script detects the CPU architecture, because the sandbox image is
  built for the architecture of your host.
- `set -eu` stops the script at the first failing command. agent-circus
  does not add it for you.

### When Hooks Run

| Command | Sandbox before | `provision` | `startup` |
| --- | --- | --- | --- |
| `up` | missing (created) | runs | runs |
| `up`, `start` | stopped (started) | runs if the script changed | runs |
| `up` | running | runs if the script changed | runs if it has not run in this boot |
| `exec` | missing or stopped | runs if the script changed | runs |
| `exec` | running | **does not run**; prints a warning if the script changed | runs if it has not run in this boot |
| `rm`, `destroy` | – | its result is lost; the next `up` runs it again | – |

The order after a boot or start is: host entries, SSH files, Git
configuration, Docker engine ready, `provision`, `startup`, daemons. So
`provision` can clone private repositories through the SSH agent, and
daemons can use what the hooks set up.

`exec` on a running sandbox never runs `provision`, so a session does not
change the sandbox under you. Run `agent-circus up` to apply a changed
`provision` script.

agent-circus compares only the **script text**. A change to `env`,
`env_passthrough` or a passed-through value does not run `provision`
again. Use `agent-circus hook run provision --force` for that.

### Hook Settings

The short form is a string with the script. The table form allows more
settings:

``` toml
[hooks.provision]
file = ".agent-circus/hooks/provision.sh"  # or: script = "..."
required = true                            # default: true for provision,
                                           # false for startup
timeout = 600                              # seconds; default: no timeout
workdir = "/workspace"                     # default: [agent] workdir
env = { NPM_CONFIG_LOGLEVEL = "warn" }     # extra variables
env_passthrough = ["NPM_TOKEN"]            # host variables for this hook
```

| Field | Default | Meaning |
| --- | --- | --- |
| `script` | – | The script text. Set `script` or `file`, not both. |
| `file` | – | A script file on the host. A relative path starts at the workspace root. agent-circus reads the file on the host at every run. |
| `required` | `true` (`provision`), `false` (`startup`) | When a required hook fails, the command exits with code 1 and skips the later steps (`startup`, daemons). The sandbox keeps running. When an optional hook fails, agent-circus prints a warning and continues. |
| `timeout` | none | Stop the hook after this many seconds. |
| `workdir` | the `[agent] workdir` | Guest working directory |
| `env` | `{}` | Extra variables |
| `env_passthrough` | `[]` | Host variables for this hook, with the same rules as the top-level `env_passthrough` |

A hook gets the same variables as a daemon: `[env]`, the
top-level `env_passthrough`, `SSH_AUTH_SOCK` (with `[ssh]`), its own
`env_passthrough`, and its `env`. If a plain name in `env_passthrough` is
not set on the host, the hook fails. Variable names must not start with
`MSB_`: msb reserves that prefix and rejects such variables. Values of
`env` that contain `$` expand inside the sandbox before the hook runs
(see ["Dollar References"](#dollar-references)).

A script that starts with `#!` runs with that interpreter. Any other
script runs with `bash`. A script can be at most 64 KiB. For larger
setups, call a script from your repository in the hook.

A failed `provision` run is due again: the next `up` or `start` runs it
again. A failed `startup` run is not repeated in the same boot; run it by
hand with `agent-circus hook run startup`.

### Writing Hook Scripts

- Make `provision` safe to run more than once. `apt-get install` and
  `docker pull` are safe. A script that appends a line to a file is not.
- A background process that a hook starts must not keep the hook's
  output open. Otherwise agent-circus waits for it. Redirect its output,
  for example `some-tunnel >/dev/null 2>&1 &`. Better: make it a daemon.
- `provision` results are lost with `agent-circus rm`, and the next `up`
  runs `provision` again. Docker images that `provision` pulls survive
  with `docker_disk_persist = true` (see [Docker and Disks](#docker-and-disks)).
- The workspace is the same folder as on the host. A tool that writes
  into it, such as `uv sync` writing `.venv`, shares that folder with
  the host. Set `UV_PROJECT_ENVIRONMENT` to a path in the sandbox if the
  host uses its own `.venv`.

### Hook Commands

| Command | Effect |
| --- | --- |
| `agent-circus hooks` | Show each hook: `up to date`, `due`, `never run` or `not configured`, the last exit code and the time of the last run. |
| `agent-circus hook run <hook>` | Run `provision` or `startup` now, if it is due. Exits with code 1 when the hook fails. |
| `agent-circus hook run <hook> --force` | Run it even when it is up to date. |
| `agent-circus hook logs <hook> [-n N] [-f]` | Show the output of the last run. |

The output of a hook appears on the terminal while it runs. A copy is in
`/var/log/agent-circus/<hook>.log` in the sandbox; each run replaces it.
In ACP mode (`exec --acp`), the output goes only to that file. If the
sandbox must boot first, an ACP start waits for the hooks. Run
`agent-circus up` once before you connect an editor to a new sandbox.

### Hooks and Agents

- The agent can change hook files and `config.toml` through the
  workspace mount. A changed hook runs at the next boot or `up`. In the
  sandbox, this gives the agent no new rights: it already runs as root.
  But the change is in your repository. Review it like other code before
  you commit it. agent-circus logs `The provision script changed since the
  last run` before it runs a changed script.
- Variables that only a hook gets (`env_passthrough` of the hook) are
  not hidden from the agent: the agent can edit the hook to print them.
- Hook variables are on the command line of the `msb` process on the
  host while the hook runs, the same as for daemons and `exec -e`.

## Docker and Disks

The sandbox image ships Docker 29. Docker 29 stores images and containers
with the overlayfs snapshotter, and that snapshotter needs a real
filesystem under `/var/lib/docker`. The sandbox root filesystem is an
overlayfs by default, and the kernel refuses to stack one overlayfs on
another. A sandbox without disk configuration therefore cannot run
containers. The sandbox boots, and every `docker` command fails with
"Cannot connect to the Docker daemon". The boot log explains why.

A `flat:` root disk (`root_disk = "flat:32G"`) is rejected at config
load: msb cannot boot an image that agent-circus loads with
`msb load` from a flat root. Use a plain size such as
`root_disk = "16G"` for more root space, and `docker_disk` for Docker.

Enable docker with a setting under `[msb.sandbox]`:

``` toml
[msb.sandbox]
# A dedicated ext4 disk for docker data, removed with the
# sandbox. Docker data does not count against the root disk size.
docker_disk = "10G"
```

Without `root_disk`, the managed root stays at the msb default of 4G.
Docker data does not count against it, but image content and rootfs
writes do. If your agents write a lot outside `/var/lib/docker`, raise
the root next to the docker disk.

dockerd runs as a supervised s6 service inside the sandbox. It is
restarted when it crashes and stopped cleanly when the sandbox stops.
`docker_stop_timeout` (default 20 seconds) bounds how long dockerd waits
for running containers at shutdown. It is passed to the sandbox at
creation, so a change needs a re-created sandbox.

Disk settings apply at sandbox creation. agent-circus warns when the
settings of an existing sandbox differ from the configuration. Remove and
re-create the sandbox to apply them:

``` shell
agent-circus rm && agent-circus up
```

Removing the sandbox deletes the docker data disk, together with all
images and containers in it. The disk survives `stop` and `start`.

### Persistent Docker Data

Large images or slow builds are expensive to recreate. Set
`docker_disk_persist = true` to keep docker data when you remove the
sandbox:

``` toml
[msb.sandbox]
docker_disk = "20G"
docker_disk_persist = true
```

agent-circus then stores `/var/lib/docker` in a named msb volume called
`agents-<project>-docker` instead of a disk that belongs to the sandbox.
`up` creates the volume on first use and reuses it when the sandbox is
created again. `rm` and `destroy` keep the volume and print its name.
Everything in it survives: images, build cache, containers, networks,
and docker volumes. Containers with a restart policy start again with
the new sandbox.

To delete the volume as well, add `--volumes`:

``` shell
agent-circus destroy --volumes
agent-circus rm -f --volumes
```

You can also delete it later with `msb volume rm agents-<project>-docker`.
`msb volume list` shows all volumes and their sizes.

Rules and limits:

- `docker_disk_persist` needs `docker_disk`. A flat root alone cannot
  persist docker data.
- The size of an existing volume cannot change. When `docker_disk` does
  not match the volume, `up` stops with an error. Set `docker_disk` to
  the size that the error names, or delete the volume.
- Only one running sandbox can use a disk volume at a time. msb refuses
  a second one, and `up` reports that the volume is in use.
- Versions before 2.1.2, and the 3.0.0 pre-releases up to rc2, ignored
  `[project] name` here and named the volume after the workspace folder.
  If `up` finds only such an old volume, it prints a warning and creates
  a new, empty volume. It does not change the old one.
- An existing sandbox keeps the disk it was created with. After you turn
  the setting on or off, `up` warns until you re-create the sandbox. The
  images on the old private disk are lost when you re-create it.
- A newer dockerd can use the data of an older one. Going back to an
  older sandbox image with an older dockerd can fail on the same volume.

Host storage lives under the msb storage root (`~/.microsandbox` by
default). A flat root or a docker disk adds its size there per sandbox.
A persistent docker volume stays there until you delete it.

## Data Stores

A data store is a named disk volume that belongs to one project and
mounts at a guest path. The data stays after you remove the sandbox and
create it again. Declare each store in the configuration:

``` toml
[[data_stores]]
name = "hermes-home"
mount_path = "/var/lib/hermes"
size = "10G"
```

All three keys are required. agent-circus names the volume
`agents-<project>.data.<store>`.

The rules for the fields:

- `name` must match `[a-z0-9][a-z0-9-]*` and have at most 40
  characters. Names must be unique in the project.
- `mount_path` must be an absolute, normalized guest path. It can
  contain only letters, digits, `/`, `_`, and `-`. msb refuses other
  characters in disk volume paths.
- `mount_path` must not overlap another store, a mount, a harness
  mount, `/workspace`, or `/var/lib/docker`.
- The exact paths `/bin`, `/boot`, `/etc`, `/home`, `/lib`, `/lib64`,
  `/opt`, `/root`, `/sbin`, `/srv`, `/tmp`, `/var`, `/var/lib`, and
  `/var/log` are reserved. The paths `/dev`, `/proc`, `/run`, `/sys`,
  `/usr`, `/opt/harnesses`, `/workspace`, `/workspaces`,
  `/var/lib/docker`, and `/var/lib/agent-circus` are reserved together
  with every path below them.
- `size` must be at least `1G`. Use a size string such as `"10G"` or
  `"2G"`.

Limits:

- An existing volume keeps its size. msb cannot change it. If the
  configuration asks for another size, `up` warns and uses the existing
  size.
- The host cannot see the files in the store. The data lives in the msb
  volume. To read the files on the host, copy them from the guest with
  `agent-circus exec` and `tar`, or use `[msb.mounts]` when a folder
  must be visible on the host.
- One running sandbox can use a store at a time. msb refuses to attach
  the volume to a second sandbox. `up` reports that the store is in use.
- Mounts are fixed at sandbox creation. After you add, remove, or change
  a store, remove and re-create the sandbox
  (`agent-circus rm -f && agent-circus up`). `up` and
  `agent-circus doctor` warn about the difference. `rm` and `destroy`
  keep the data stores unless you give `--data`.

### Back Up and Restore a Store

Stop the programs that write to the store before you make the archive.
For a daemon that uses the store, run `agent-circus daemon stop <name>`.
After the restore, start the daemon again with
`agent-circus daemon start <name>`.

Write the tar archive below `/workspace`. That directory is the host
workspace, so the archive appears on the host:

``` shell
agent-circus exec -- tar -czf /workspace/hermes-home-backup.tar.gz \
  -C /var/lib/hermes .
```

The archive can contain secrets such as passwords and tokens. Do not
commit the archive to Git.

To restore the store, start the sandbox and unpack the archive:

``` shell
agent-circus exec -- tar -xzf /workspace/hermes-home-backup.tar.gz \
  -C /var/lib/hermes
```

To make sure that the archive is complete, list its content with
`tar -tzf /workspace/hermes-home-backup.tar.gz`.

### Move to a Larger Store

Make the backup first. Then make sure that the archive is complete with
`tar -tzf`.

For a project store, change the `[[data_stores]]` entry to a new name
and a larger size at the same `mount_path`. Stop the daemon that uses the
store, remove the sandbox with `agent-circus rm -f` so the old store
stays, then run `agent-circus up`. The daemon starts again with the new
sandbox and can write to the new store. Stop it with
`agent-circus daemon stop <name>` before you restore the archive. Restore
the archive, then start the daemon with
`agent-circus daemon start <name>`. Make sure that the data is complete,
then delete the old volume:

``` shell
agent-circus exec -- tar -xzf /workspace/hermes-home-backup.tar.gz \
  -C /var/lib/hermes
agent-circus msb volume rm agents-<project>.data.hermes-home
```

For a harness store, the project entry must keep the store name. A
project entry with a new name at the same path stops `up` with an
overlap error. Stop the daemon that uses the store, make the backup, and
make sure that the archive is complete with `tar -tzf`. Remove the
sandbox with `agent-circus rm -f`. Delete the old volume with
`agent-circus msb volume rm agents-<project>.data.<store>`. Add a project
entry with the same name and the larger size. Then run
`agent-circus up`. The daemon starts again with the new sandbox and can
write to the new store. Stop it with `agent-circus daemon stop <name>`
before you restore the archive. Restore the archive, then start the
daemon with `agent-circus daemon start <name>`.

After you delete the old volume, the archive is the only copy of the
data. Make sure that the archive is complete before you delete the
volume.

`rm` and `destroy` keep the data store volumes and print their names.
Add `--data` to delete them:

``` shell
agent-circus destroy --data
agent-circus rm -f --data
```

`--data` cannot be undone. `--volumes` keeps its meaning and deletes
only the persistent docker volume.
