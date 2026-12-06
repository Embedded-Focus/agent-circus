# Operations and Troubleshooting

This page describes the logs of the sandbox, the `doctor` command, known problems and their fixes, and the limitations of agent-circus.

## Logs

The command `agent-circus logs` shows the log output of the sandbox VM. It
reads the log files that the sandbox services write inside the guest and
prefixes every line with its source in square brackets, in the style of
`docker compose logs`:

``` text
[kernel] [    0.079527] Run /init.krun as init process
[bridge] --- circus-ssh-agent-bridge start 2026-01-01T10:00:02+00:00
[dockerd] time="2026-01-01T10:00:00.000000000Z" level=info msg="Starting up"
[hook.provision] gcx config set stacks.default.stack default
[daemon.opencode-web] 2026-01-01 10:00:03.123456789 --- circus-daemon opencode-web start 2026-01-01T10:00:03+00:00
[daemon.opencode-web] 2026-01-01 10:00:03.456789012 server listening on http://0.0.0.0:4096
```

| Label | Source name | Guest path | Content |
| --- | --- | --- | --- |
| `[kernel]` | `kernel` | `dmesg` in the guest | Kernel messages |
| `[bridge]` | `bridge` | `/tmp/ssh-agent-bridge.log` | The SSH agent bridge |
| `[dockerd]` | `dockerd` | `/tmp/dockerd.log` | The Docker engine daemon |
| `[hook.<name>]` | `hooks` | `/var/log/agent-circus/*.log` | The last run of each hook |
| `[daemon.<name>]` | `daemons` | `/var/log/circus-daemons/*/current` | Each [[daemons]] entry |

The output is grouped by source; the order above is a display
convention, not event time. The kernel section comes first because its
ring buffer covers the boot. The bridge and dockerd s6 services start
independently, so their real relative order is not guaranteed. The
command does not merge lines by event time.

``` shell
agent-circus logs               # all sources, last 50 lines each
agent-circus logs -n 200        # more lines per source
agent-circus logs dockerd       # one source only
agent-circus logs dockerd kernel  # several sources
agent-circus logs -t            # podman-style leading timestamps
agent-circus logs -f            # follow all sources, labels included
agent-circus logs --list        # list the sources and their guest paths
```

`-t`/`--timestamps` moves the stamps that sources embed in their lines
to a podman-style leading position (RFC 3339, like `podman logs -t`).
It does not sort lines:

``` text
2026-01-01T10:00:03.456789012+00:00 [daemon.opencode-web] server listening on http://0.0.0.0:4096
2026-01-01T10:00:00.000000000Z [dockerd] level=info msg="Starting up"
```

Only lines that carry a stamp change:

- Daemon lines carry s6-log stamps. s6-log stamps record when the
  logger receives a complete line and contain no timezone; agent-circus
  generates the daemon loggers with `TZ=UTC0`, so `-t` can label them
  `+00:00`. Daemon logs written by an older sandbox (before this
  guarantee) may carry another timezone and stay ambiguous; re-create
  the sandbox or restart its daemons to switch new lines to UTC.
- dockerd writes its own wall-clock timestamp on most of its lines
  (logrus `time="..."` fields).
- The kernel stamps are time since guest boot (`[    0.064705]` = 65 ms
  after power-on), not wall-clock time.
- Bridge and hook lines do not have a timestamp on every line.

Unstamped lines and the kernel stamps print unchanged; agent-circus
never invents a timestamp and never sorts lines.

The kernel source reads `dmesg` in the guest. Follow mode prints a
limited `dmesg` snapshot first and then follows only new records with
`dmesg --follow-new`, which needs a readable `/dev/kmsg`. A kernel
record arriving between the snapshot and the follower start can be
missed.

By default every line carries its source label. With `--no-labels`, each
file is printed under a `==> path <==` header (the `tail` multi-file
style) and the lines stay as the services wrote them; following without
labels runs a single plain `tail -F`, joined by the two-stage kernel
follower when the kernel is selected.

``` text
==> /tmp/dockerd.log <==
time="2026-01-01T10:00:00.000000000Z" level=info msg="Starting up"
```

To follow a single daemon instead of all sources, use
`agent-circus daemon logs -f <name>`.

The command needs a running sandbox: a stopped sandbox keeps no guest
processes, and a sandbox that failed to boot wrote nothing this command
can reach. `agent-circus logs -f` ends when you press Ctrl-C; the sandbox
keeps running. With labels, follow mode runs one labeled `tail -F`
pipeline per file (plus the two-stage kernel follower) in the guest;
the pipelines share one output stream, so line order is preserved
within each source, but sources interleave by arrival.

## Doctor

`agent-circus doctor` answers one question: can this workspace create and run
its agent sandbox, and if not, what must you fix?

``` shell
agent-circus doctor [--workspace PATH] [--verbose] [--format text|json]
```

Doctor is read-only. It does not create, start, stop, or remove a sandbox,
and it does not change configuration, files, or ports. It reads files,
probes ports, runs read-only msb commands, and runs small fixed probes in
an already-running sandbox. It reports every problem with a remedy, but it
never applies the remedy itself.

Every check reports one of four states:

| Status | Meaning |
| --- | --- |
| `PASS` | The condition is healthy. |
| `WARN` | The condition can cause trouble, but does not block normal use. |
| `FAIL` | The condition breaks the sandbox workflow. |
| `SKIP` | The check does not apply, or a prerequisite is missing. |

Doctor exits with code `0` when no check failed. It exits with code `1` when
at least one check failed. Warnings and skipped checks alone keep exit
code `0`. Doctor runs all checks, even when one of them fails.

The text report prints one row per check, a remedy for problems, and a
count line:

``` text
Agent Circus Doctor

PASS  host.platform     Linux x86_64, Python 3.13.2, agent-circus 2.0.0
PASS  config.parse      Configuration is valid.
PASS  msb.binary        msb binary found.
PASS  msb.version       msb 0.7.12 matches microsandbox 0.7.12.
PASS  msb.storage       msb can read its sandbox storage (2 sandbox(es) known).

5 passed
```

For scripts and bug reports, `--format json` prints one JSON document and
nothing else:

``` json
{
  "schema_version": 1,
  "ok": true,
  "summary": {"pass": 5, "warn": 0, "fail": 0, "skip": 0},
  "results": [
    {
      "id": "config.parse",
      "status": "pass",
      "summary": "Configuration is valid.",
      "detail": null,
      "remedy": null
    }
  ]
}
```

`ok` is `true` exactly when no check failed. `schema_version` stays `1`
until the shape changes.

`--verbose` adds safe diagnostic detail, such as resolved paths. It never
prints secret values.

Doctor never prints:

- Values from `[env]` or `env_passthrough`.
- Environment variable values.
- SSH keys, agent socket contents, tokens, or passwords.
- Contents of copied agent configuration files, hook scripts, or daemon
  environment files.

Doctor can print environment variable names, paths, sandbox names, port
numbers, versions, and short known error messages.

### What Doctor Checks

Doctor runs these checks in a fixed order. Every check ID is stable, so
scripts can rely on it.

| Check | What it reports |
| --- | --- |
| `host.platform` | Operating system, architecture, Python version, agent-circus version. |
| `host.git` | That Git is installed and answers. Missing Git is a warning. |
| `config.parse` | That the merged user and project configuration is valid. |
| `config.paths` | That configured host paths exist. Missing required mount sources fail. Missing optional agent config directories warn. |
| `workspace.worktree` | That the workspace is not a linked Git worktree. A linked worktree fails. |
| `workspace.worktrees` | That registered Git worktrees exist on the host. Missing ones warn. |
| `workspace.skill_links` | That skill links resolve in the sandbox. Broken links warn. |
| `msb.binary` | That an msb binary was found (configured, bundled, or on `PATH`). |
| `msb.version` | That the msb binary reports a version. Drift from the `microsandbox` package warns. |
| `msb.storage` | That msb can read its sandbox storage. Known permission problems fail. |
| `msb.image` | That the current image tag is in the msb image cache. A missing image warns. The summary shows the tag. |
| `ports.forwarded` | That configured host ports are free. Ports held by this workspace's own running sandbox do not warn. |
| `ports.proxy` | That the central proxy port answers like the agent-circus proxy. Another listener or no listener warns. |
| `sandbox.exists` | That the workspace sandbox exists. A missing sandbox warns. |
| `sandbox.state` | The lifecycle state of the sandbox. A stopped or failed sandbox warns. |
| `sandbox.image` | That the sandbox uses the current image. An older image warns. |
| `sandbox.ports` | That the sandbox's published ports match the configuration. Drift warns. |
| `sandbox.disks` | That the sandbox's disks match the configuration. Drift warns. |
| `sandbox.mounts` | That the sandbox has the configured mounts: the git worktree mirror, agent config directories, and skill directories. Missing mounts warn. |
| `sandbox.host_cas` | That the sandbox was created with the configured `trust_host_cas` setting. Drift warns. |
| `sandbox.exec` | That a command can run in the sandbox (a running sandbox only). |
| `sandbox.init` | That s6-overlay is PID 1 in the sandbox, when the sandbox needs a service supervisor. |
| `sandbox.docker` | That dockerd answers in the sandbox, when Docker is enabled. |
| `sandbox.ssh_agent` | That the forwarded SSH agent is reachable, when `[ssh]` is configured. |
| `sandbox.daemons` | The s6 state of the configured daemons. A stopped daemon warns, a crash-limited daemon fails. |
| `sandbox.router` | That the router runs in the sandbox, when the configuration exposes routes. |

Static drift checks (ports, disks, mounts, sandbox.image) also run for a stopped sandbox.
Runtime probes (`sandbox.exec`, `sandbox.init`, `sandbox.docker`,
`sandbox.ssh_agent`, `sandbox.daemons`, `sandbox.router`) only run in a
running sandbox, and skip otherwise. Doctor never starts, stops, or
repairs a sandbox.

## Troubleshooting

If the sandbox boots but the Docker engine stays unreachable, read the
log of dockerd:

``` shell
agent-circus logs dockerd
```

The log contains one `--- circus-dockerd start` line per (re)start of the
service, including restarts after a crash. The command
`msb exec agents-<project> -- /command/s6-rc -a list` lists the services
that s6 currently runs.

If a command fails with a message about the msb storage root and path
substitution, an ancestor of the msb storage root is writable by other
accounts. The msb storage root is `~/.microsandbox` by default. Fix the
directory named in the error. Then run `umask` in your shell to make sure
that new directories get safe permissions:

``` shell
chmod g-w,o-w ~/.microsandbox
```

If `up` or `start` reports that dockerd did not become ready, the warning
names the probe error and the diagnostic commands. Run the commands from the
warning and compare their output with the dockerd log
(`agent-circus logs dockerd`).

If `docker` commands fail with "Cannot connect to the Docker daemon" and
the boot log says that the docker data root is on overlayfs, docker is
not enabled for this sandbox. Add `docker_disk = "10G"` or
`root_disk = "flat:32G"` under `[msb.sandbox]`, then remove and re-create
the sandbox. See the Docker and Disks section.

If `agent-circus build` reports that your account cannot use the Docker
daemon, the `docker` command exists but the account has no access to the
Docker daemon socket. agent-circus never runs `sudo`. Install Podman. It
builds without root rights and is the recommended fix. Membership in the
`docker` group also works, but it gives root rights on the host. Build the
image by hand only if neither is possible, then load the archive with
`agent-circus import`. Run the commands in your project directory. To find
the path for `<Dockerfile>`, run `agent-circus build --engine docker` once.
An explicit engine skips the engine check, so the command prints the path
in its "Building ..." line. Then it fails, because your account cannot use
the Docker daemon:

``` shell
sudo docker build -f <Dockerfile> --target agents -t docker.io/library/msb-agents:26 .
sudo docker save -o msb-agents.tar docker.io/library/msb-agents:26
sudo chown "$USER" msb-agents.tar
agent-circus import msb-agents.tar
```

If a forwarded port answers with `Empty reply from server`, see the
Port Forwarding section under Networking: the server inside the sandbox is
bound to `127.0.0.1` in the guest and must be restarted on `0.0.0.0`.

If `ssh-add -l` inside the sandbox reports that it cannot connect to the
agent, see the SSH Agent Forwarding section. Common causes are a missing
`[ssh]` table at sandbox creation, a stopped host agent, or a sandbox
created before the image rebuild.

If a name from your host hosts file does not resolve inside the sandbox,
see the Host Entries section. Check that the `[hosts]` table is present,
that the pattern matches the name, and that `agent-circus up` ran after the
last change to the host file.

If a mounted directory is empty inside the sandbox, make sure that the host
path in the configuration contains files. agent-circus fails the boot when a
host path does not exist or is not a directory, but it cannot see inside
the directory, so an empty source produces an empty guest directory.

If the dashboard shows "Not available" for CPU, RAM, and root disk of a
running sandbox, but it shows the Docker disk, read
[Known Issues](known-issues.md#no-resource-metrics-after-a-host-suspend).
A host suspend is a known cause. Restart the sandbox to fix it.

When a command fails and you cannot tell why, run `agent-circus doctor`.
It reports the workspace, configuration, and sandbox health with a remedy
for each problem. Warnings can describe optional or currently harmless
issues; only failed checks block the sandbox workflow. See the Doctor
section for details.

## Limitations

msb is beta software. agent-circus pins the msb version through the
`microsandbox` package and warns about version drift, but command line flags
can still change between releases.

One workspace maps to one sandbox, and all harnesses of a workspace share
it. Commands in the sandbox run as root, because the Docker engine in the
guest needs root. There is no per-agent user separation yet.

agent-circus does not start sidecar containers. Features of agent-circus that
need companion containers, for example llama.cpp or claude-mem, have no
agent-circus equivalent yet. A process that runs in the sandbox itself can
run as a [daemon](networking.md#daemon-settings).
