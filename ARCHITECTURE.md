# Architecture

This document describes how the repository is structured, how the tool
works internally, and what we learned while building it. It is written
for developers and coding agents that continue work on the repository.
User-facing documentation lives in `README.md` and `docs/`. Migration
help for 1.x users lives in `MIGRATING.md`. Working rules for agents live in
`AGENTS.md`.

Last updated: 2026-12-13.

## 1. Purpose

The repository ships one Python distribution (`agent-circus`, see
`pyproject.toml`) with one CLI. The CLI runs AI coding-agent harnesses
(Claude Code, Codex, Mistral Vibe, OpenCode, Pi) in isolation:

| CLI | Isolation | Backend |
|---|---|---|
| `agent-circus` | One microVM per workspace, all harnesses inside | microsandbox (`msb` CLI, bundled in the `microsandbox` wheel) |

A sandbox is a microVM that msb creates and runs. One word, one
meaning: this document says sandbox for the microVM and guest for the
system inside it.

The maintainer script `scripts/update_templates.py` refreshes the base
image pins and the built-in harness versions. It is not part of the
wheel.

The CLI reads the project config file `.agent-circus/config.toml`, plus
a user-global layer at `$XDG_CONFIG_HOME/agent-circus/config.toml`. It
interprets only the keys it supports and ignores the rest (unsupported
top-level keys are logged as warnings). Settings that map directly to
msb live under `[msb]`. All other agent-circus settings live at the top
level. See `docs/configuration.md` for the full reference.

The CLI provides these command groups:

- Project and sandbox lifecycle: `init`, `up`, `stop`, `start`,
  `destroy`, `rm`, `exec`.
- Images: `build` (prepare the composite image), `image pull`,
  `image prune`, `volumes`.
- Harnesses: `harness` (list, install, new).
- Observation: `version`, `ps`, `doctor`, `logs`.
- Host services: `proxy` (with the dashboard and browser shell), `urls`,
  `dashboard`.
- Guest services: `daemons` (start, stop, restart, logs), `hooks`
  (run, logs).

## 2. Repository layout

```
src/
  agent_circus/          agent-circus CLI (microsandbox based)
    harnesses/           built-in harness definitions (harness.toml,
                         install.sh, npm manifests)
    templates/           guest dependencies: circus_router.py,
                         dashboard pages, project-config.toml
  images/base/           base image (Dockerfile, README); published by
                         .github/workflows/publish-base-image.yml
hatch_build.py           build hook: embeds the source commit
tests/                   pytest suite
scripts/                 maintainer scripts (update_templates.py)
README.md                user docs: overview and getting started
docs/                    user docs: guides and reference
MIGRATING.md             migration guides (2.x to 3.0, 1.x to 2.x)
AGENTS.md / CLAUDE.md    agent working rules (CLAUDE.md includes AGENTS.md)
```

The Docker/Podman implementation of 1.x lives on the `v1` branch only.

## 3. High-level component view

```mermaid
flowchart LR
    user([Developer / Editor via ACP])
    cfg[(".agent-circus/config.toml<br/>+ user-global config.toml")]
    registry(["ghcr.io:<br/>agent-circus-base"])

    subgraph pkg["Python distribution: agent-circus"]
        ac["agent-circus CLI<br/>(agent_circus)"]
        harnesses["built-in harness<br/>definitions"]
        msbwheel["microsandbox wheel<br/>(bundled msb binary)"]
    end

    subgraph host["Host"]
        cache["layer + blob caches<br/>(XDG_CACHE_HOME)"]
        msb["msb runtime"]
        proxy["agent-circus proxy<br/>127.0.0.1:7700<br/>+ dashboard on localhost"]
        agent[(ssh-agent socket)]
        hostfiles[("~/.claude, ~/.codex, ~/.pi,<br/>/etc/hosts, ~/.ssh/*")]
    end

    subgraph vm["microVM agents-&lt;project&gt;"]
        guest["all harnesses + dockerd<br/>+ SSH agent bridge + circus-router"]
    end

    user -- "runs CLI commands" --> ac
    cfg -- "provides configuration" --> ac
    registry -- "base image pull (own client)" --> cache
    harnesses -- "install.sh in installer sandbox" --> cache
    cache -- "msb load (composite image)" --> msb
    ac -- "bundles msb wheel" --> msbwheel
    msbwheel -- "provides msb binary" --> msb
    msb -- "creates and runs sandbox" --> guest
    proxy -. "per-connection TCP splice" .-> guest
    hostfiles -. "bind mounts / file copy" .-> guest
    agent -. "vsock route" .-> guest
```

## 4. agent-circus

### 4.1 Concepts

One project per workspace, one sandbox per project. The project name
(`[project] name` or the sanitized workspace directory name) is the
public identifier. The internal sandbox name is `agents-<project name>`
(`projects.resolve_project_identity`). A sandbox belongs to agent-circus
only when its name is valid and it has exactly one bind mount at
`/workspace`. The host side of that mount is the recorded workspace, and
every workspace-scoped command verifies it (`projects.py` owns this
rule). Configuration parsing rejects any `[msb.mounts]` `"."`
destination other than `/workspace`, so an unusable sandbox cannot be
created.

The guest runs as root. Guest paths for user config are under `/root`
(for example `/root/.claude`, `/root/.ssh`).

agent-circus talks to the runtime through the Python SDK of the
`microsandbox` package. The gateway in `msb_sdk.py` owns all SDK access
and maps SDK results and errors to the agent-circus types. A few calls
still run the `msb` binary directly: the `agent-circus msb`
passthrough, the doctor version read, the live `active_config` inspect
read, and image and volume writes inside the sync executors.
`tests/test_direct_binary_calls.py` guards that list.

msb binary resolution (`msb.py`) tries four sources in order:
`MSB_PATH` from the environment, then `[msb] binary`, then the binary
bundled in the `microsandbox` wheel, then `msb` on `PATH`. `MSB_PATH`
gives the SDK's own resolver its highest precedence, so agent-circus
reads it first too and both paths run the same binary. `MSB_PATH` and
`[msb] binary` together must name the same file; a mismatch fails
resolution with an error that names both paths. A version drift
warning applies only to non-bundled binaries. The expected version is
the installed `microsandbox` distribution (no hard-coded fallback).

The image pipeline (see `base_image.py`, `harness.py`,
`harness_installer.py`, `layers.py`, `composite.py`, `oci/`):

1. **Base image release.** `images/base/Dockerfile` is published by
   `.github/workflows/publish-base-image.yml` to
   `ghcr.io/embedded-focus/agent-circus-base` and signed with cosign.
   Its label `io.agent-circus.image-api` is the contract version between
   agent-circus and the image (see `images/base/README.md`).
2. **Pull.** agent-circus pulls the base with its own registry client
   (no podman, no docker) into the blob cache
   `$XDG_CACHE_HOME/agent-circus/oci/blobs`, by the `[image] pull`
   policy. A new image-api major asks first (`--yes` answers).
3. **Harness layers.** Each enabled harness installs with its
   definition in a short-lived installer sandbox
   (`circus-harness-installer`); the result is a tar in
   `$XDG_CACHE_HOME/agent-circus/layers/<key>.tar`. The key hashes the
   definition files, the effective versions, the image-api major, and
   the CPU architecture.
4. **Composition.** `composite.py` writes the base layers plus the
   harness layers in name order as a docker-archive tar and `msb load`
   imports it as `localhost/agent-circus:<hash12>`. `up` and `exec`
   prepare it when they create a sandbox; `build` prepares it without
   one. An existing sandbox keeps its image; a drift warning explains
   how to re-create it. `image prune` removes unused composites, layers,
   and blobs; `is_legacy_agent_image` in `images.py` still recognizes
   2.x images for `image prune --legacy`.

The boot path is always a detached SDK create with the `init` option
set (`Sandbox.create(..., detached=True, init=...)` through the
gateway, never a plain create), so s6-overlay becomes PID 1 and starts
the services.

### 4.2 Internal view: modules

```mermaid
flowchart TB
    cli["cli.py (Typer app)<br/>version, init, ps, doctor, volumes, rm,<br/>build, image (pull/prune), harness<br/>(list/install/new), up, stop, logs, start,<br/>destroy, exec, daemons, urls, dashboard,<br/>hooks, proxy"]

    subgraph cfg["Configuration"]
        config["config.py<br/>layering, parse_*(), AgentCircusConfig,<br/>effective_mounts, shadow masks, constants"]
        envs["envs.py<br/>env_passthrough, -e parsing, redaction"]
        projectinit["project_init.py<br/>starter config for agent-circus init"]
    end

    subgraph builders["Pure builders and parsers"]
        sandbox["sandbox.py<br/>guest command builders, inspect parsers<br/>(ports, disks, binds, masks), root disk spec"]
        execb["exec_.py<br/>guest script builders and command variants<br/>(trust, codex repair, hosts block, ssh probe)"]
        images["images.py<br/>image argv for the sync executors, list parsers,<br/>legacy 2.x image recognition"]
        ps["ps.py<br/>table / json / quiet output"]
        volumesb["volumes.py<br/>table / json output for volumes"]
    end

    subgraph imagep["Image pipeline"]
        base["base_image.py<br/>pull policy, stored base, image-api check"]
        oci["oci/<br/>registry client, blob cache, state,<br/>compose, archive readers"]
        harness["harness.py<br/>definition loading, selection, pins,<br/>mount resolvers, collect_sandbox_mounts"]
        installer["harness_installer.py<br/>guest install script, layer tar,<br/>exit-code meaning"]
        layers["layers.py<br/>layer cache, keys, orphan files"]
        composite["composite.py<br/>compose base + layers, load, index"]
        prune["prune.py<br/>plan and run of image prune"]
    end

    subgraph lifecycle["Lifecycle, drift, and hooks"]
        drift["drift.py<br/>shared sandbox-vs-config comparisons<br/>(mounts, ports, disks, host CAs, shadows)"]
        gitworktree["gitworktree.py<br/>detect linked Git worktrees,<br/>mirror helpers"]
        hooks["hooks.py<br/>provision and startup hooks:<br/>script generation, output parsing"]
    end

    subgraph features["Feature helpers"]
        ssh["ssh_agent.py<br/>stable agent link, sandbox env,<br/>ssh file copies"]
        hosts["hosts.py<br/>parse, select, validate,<br/>render host lines"]
        gitc["gitconfig.py<br/>resolve host gitconfig,<br/>check public keys, render<br/>managed gitconfig"]
        hostports["hostports.py<br/>host port availability, pick_free_port"]
        proxyb["proxy.py<br/>host proxy: *.localhost routing,<br/>RouterResolver (gateway router lookup)"]
        stats["proxy_stats.py<br/>ConnectionTracker: per-connection<br/>records, route totals, traffic buckets"]
        dash["dashboard.py / dashboard_http.py<br/>collector, view builders, hints,<br/>HTTP app for localhost hosts"]
        dashhist["dashboard_history.py<br/>bounded in-memory resource history"]
        webshell["webshell.py / websocket.py<br/>browser shells: token, Origin check,<br/>gateway shell sessions, RFC 6455 server"]
        browserproto["browser_protocol.py<br/>protocol version shared by the<br/>bundled pages and the proxy"]
        publicurl["public_url.py<br/>public proxy URL behind a reverse proxy"]
        routerb["router.py<br/>router install script, base64 transport"]
        tracing["tracing.py<br/>TraceSession: resource samples,<br/>ACP transport events, payloads"]
        skills["skills.py / system_skills.py / skills_installer.py<br/>skill store, mounts, installer sandbox"]
        scaffold["harness_scaffold.py<br/>harness new: template and built-in copy"]
    end

    subgraph diagnostics["Diagnostics"]
        doctor["doctor.py<br/>read-only workspace checks"]
        logs["logs.py<br/>guest log sources and<br/>guest scripts for agent-circus logs"]
    end

    msb["msb.py<br/>resolve binary, version check,<br/>MsbInvoker for the remaining<br/>direct calls, remediation hints"]
    sdk["msb_sdk.py<br/>SDK gateway: boot, list, saved config,<br/>exec, streams, attach, copy, metrics,<br/>volumes, images"]

    cli -- "parses and layers" --> config & envs
    cli -- "builds guest commands and output" --> sandbox & execb & images & ps & volumesb
    cli -- "prepares the image" --> base & harness & installer & layers & composite & prune
    cli -- "applies lifecycle state" --> drift & gitworktree & hooks
    cli -- "applies feature state" --> ssh & hosts & hostports & tracing & gitc
    cli -- "installs proxy + router" --> proxyb & routerb & publicurl
    cli -- "installs system skills" --> skills
    cli -- "answers questions" --> doctor & logs
    cli -- "talks to the runtime through" --> sdk
    sdk -- "pins the resolved binary" --> msb
    cli -- "resolves and invokes" --> msb
    proxyb -- "connection records" --> stats & dash
    dash -- "keeps resource history" --> dashhist
    dash -- "serves bundled pages" --> browserproto
    dash -- "opens browser shells" --> webshell
    composite -- "loads the archive with" --> msb
    harness -- "reads config tables from" --> config
    sandbox -- "validates mounts against" --> config
    ssh -- "reads layered config" --> config
```

The map shows the main modules. `src/agent_circus/` holds a few more
small helpers (`exceptions.py`, `utils.py`, `build_info.py`, and
others).

### 4.3 Internal view: `up` / `exec` boot sequence

`_ensure_sandbox_running()` in `cli.py` is the core. `up` calls it
directly. `exec` calls it before running the command, so every `exec`
also refreshes host-derived state. The order below follows the code.

```mermaid
sequenceDiagram
    autonumber
    participant CLI as agent-circus (cli.py)
    participant Host as Host checks
    participant MSB as msb runtime
    participant Guest as Guest VM

    CLI->>Host: fail on a linked Git worktree (host-side check)
    CLI->>MSB: resolve project target and sandbox ownership
    CLI->>Host: repair and warn on worktrees, warn on broken skill links
    CLI->>Host: validate effective_mounts() and additional_dirs
    CLI->>Host: [ssh] refresh_agent_link() (fatal if no SSH_AUTH_SOCK)
    CLI->>MSB: pull base / install layers / compose + load image (when needed)
    CLI->>MSB: gateway: list sandboxes
    alt sandbox running
        Note over CLI,Guest: reuse
    else sandbox stopped
        CLI->>Host: warn if the router host port is occupied
        CLI->>MSB: gateway: start sandbox
    else no sandbox
        CLI->>Host: fail if the docker volume is attached elsewhere (docker_disk_persist)
        CLI->>MSB: gateway: Sandbox.create, detached, with init<br/>(mounts, ports, vsock, env, root disk, CA patch)
        MSB->>Guest: boot, s6-overlay as PID 1 (--init auto), services start
    end
    CLI->>Guest: gateway exec: pi trust.json
    CLI->>Guest: gateway exec: Claude Code folder trust
    CLI->>Guest: gateway exec: codex daemon symlink repair
    CLI->>Guest: gateway copy: ~/.ssh/config, known_hosts ([ssh])
    CLI->>Guest: gateway exec + copy: managed git config, host gitconfig, signing key ([git])
    CLI->>Guest: gateway exec: install the git wrapper for worktree locations ([git])
    CLI->>Guest: gateway exec: ssh-add -l probe ([ssh], warn only)
    CLI->>MSB: gateway saved config: drift warnings (config, skills, ports, disks, mounts, host CAs)
    CLI->>Guest: gateway exec: docker info until ready (if docker enabled)
    CLI->>Guest: gateway exec: due project hooks (provision new/changed, startup once per boot)
    CLI->>Guest: gateway exec: install circus-router s6 service + routes.json (best-effort)
    CLI->>Guest: gateway exec: register [[daemons]] with s6, wait for their ports
```

All per-boot guest steps are best-effort: failures log warnings and
never block the boot. Host-side validation errors are fatal before any
msb call. In a sandbox that is already running, agent-circus applies
the router and daemons only when the command asked for it (`up` with
daemon sync). A plain `exec` refreshes the state above but does not
touch them.

### 4.4 Internal view: inside the guest

```mermaid
flowchart TB
    subgraph guest["microVM agents-&lt;project&gt;"]
        init["PID 1: s6-svscan (s6-overlay)<br/>supervises and restarts services"]
        agentd["/init.krun: msb guest agent<br/>(exec, copy; child of PID 1)"]
        ca["circus-ca-import (oneshot)<br/>import /.msb/tls/ca.pem,<br/>update-ca-certificates"]
        dockerd["circus-dockerd (longrun)<br/>only if /var/lib/docker is usable<br/>log: /tmp/dockerd.log"]
        socat["circus-ssh-agent-bridge (longrun)<br/>only if CIRCUS_SSH_AGENT_VSOCK_PORT set<br/>/run/ssh-agent.sock <-> VSOCK 2:22022<br/>log: /tmp/ssh-agent-bridge.log"]
        execs["gateway exec sessions:<br/>harnesses, ACP streams, setup scripts"]
        daemons["circus-daemon-&lt;name&gt; (runtime s6 services, [[daemons]])<br/>/run/service/circus-daemon-&lt;name&gt;<br/>env: /run/circus-daemons (tmpfs, 0700)<br/>log: /var/log/circus-daemons/&lt;name&gt;"]
        router["circus-router (runtime s6 service, one per sandbox)<br/>/run/service/circus-router<br/>script: /run/circus-router/router.py<br/>routes: /run/circus-router/routes.json (mtime-reloaded)<br/>status: Host _circus, /status JSON (routes, reachability)<br/>log: /var/log/circus-router"]
        msbdir["/.msb: scripts/, tls/, heartbeat.json, rootfs"]
        disks["/workspace (bind), /workspaces/&lt;name&gt; (bind),<br/>/root/.claude, /root/.codex (bind),<br/>/var/lib/docker (mount-owned ext4 disk,<br/>or named volume with docker_disk_persist)"]
    end
    init -- "supervises" --> agentd
    init -- "runs oneshot" --> ca -- "starts after CA import" --> dockerd
    init -- "starts longrun" --> socat
    init -- "parents exec processes" --> execs
    init -- "starts runtime services" --> daemons
    init -- "starts runtime service" --> router
    daemons -. "serve on 127.0.0.1:port" .-> router
    msbdir -. "provides ca.pem" .-> ca
```

The image defines the base services inline in the base image
Dockerfile (`images/base/Dockerfile`, with `printf`): CA import as a
oneshot, SSH agent bridge and dockerd as longruns. s6-overlay is PID 1 (the SDK boot passes the `init` option) and
supervises them, and msb's guest agent `/init.krun` keeps running as
its child. Idle services run `sleep infinity`, because s6 restarts a
longrun that exits.

#### Shutdown

`msb stop` does not reach PID 1 any more. msb sends `core.shutdown` to
`/init.krun`, which no longer is PID 1, so msb 0.8.4 keeps the status
`draining` forever. `agent-circus stop` therefore runs `kill -TERM 1`
in the guest. It waits for msb to report the sandbox as stopped
(`stop_timeout`) and forces the stop after that.

#### Docker in the guest

dockerd needs a real filesystem for `/var/lib/docker`, because overlayfs
on overlayfs fails. Docker is enabled by `[msb.sandbox] docker_disk`
(`--mount-owned /var/lib/docker:kind=disk,size=...`) or a flat root
(`root_disk = "flat:..."`). Without one of them, the dockerd service
logs an explanation and idles.

With `docker_disk_persist = true`, the docker disk is a named msb volume
`agents-<project>-docker`
(`--mount-named <vol>:/var/lib/docker:kind=disk,size=...`) that outlives
the sandbox. Before the boot, agent-circus reads the volume list through
the gateway and stops on a kind or size mismatch, because
`msb volume inspect` has no JSON output. msb attaches a disk volume to
one sandbox at a time. A refused boot still leaves a
sandbox record, and agent-circus removes that record. `rm`/`destroy`
keep the volume unless `--volumes` is given. `agent-circus volumes`
lists the volumes and their capacity.

Go programs (dockerd) cache the system cert pool per process. The CA
import oneshot therefore runs before dockerd starts.

#### Daemons

Daemons (`[[daemons]]`, `daemons.py`) are not baked into the image.
The daemon list holds the project `[[daemons]]` entries and the daemons
from enabled harness definitions, in harness name order. A project
entry with the same name replaces a harness entry. After every boot
(`up` and `start`), and again on a running sandbox
during `up`, agent-circus runs one install script. The script does four
things:

- It mounts a private tmpfs at `/run/circus-daemons` for the environment
  files (secrets).
- It writes `/run/service/circus-daemon-<name>/` with `run`, `finish`,
  `timeout-kill`, `down` (when `autostart = false`), and `log/run` with
  s6-log. It removes daemons that left the config.
- It passes the environment files base64-encoded in
  `--env CIRCUS_DAEMON_ENV_<NAME>` of that exec.
- It runs `s6-svscanctl -an /run/service` so s6 picks up the changes.

`/run` is on the root disk, but s6-overlay resets `/run/service` on
every boot. That is why the install runs after every boot.

A daemon that exits often does not restart forever. The `finish` script
exits 125 (s6: do not restart) after 5 exits within 60 s and leaves a
`failed` marker. `agent-circus stop` stops all daemons with
`s6-svc -wD -d` before `kill -TERM 1`. A test daemon got no clean
SIGTERM from the s6-overlay shutdown alone.

#### Project hooks

Project hooks (`[hooks]`, `hooks.py`) are not baked into the image
either. agent-circus generates the hook scripts on the host and runs
them in the guest as gateway exec calls, after the dockerd check and
before the router and daemons. A check script in the guest reports
which hooks are due. The `provision` hook is due when its script is new
or changed, and the `startup` hook is due once per boot. A due
`provision` hook runs during `up` and `start`. A plain `exec` only
reports it.

### 4.5 Internal view: SSH agent forwarding

```mermaid
flowchart LR
    hostagent[("host ssh-agent<br/>$SSH_AUTH_SOCK<br/>(changes per login)")]
    link["stable symlink<br/>$XDG_RUNTIME_DIR/agent-circus/ssh-agent.sock<br/>(fallback ~/.cache/agent-circus/)"]
    route["vsock route<br/>link:22022<br/>(fixed at creation)"]
    bridge["guest socat<br/>VSOCK-CONNECT:2:22022"]
    gsock["/run/ssh-agent.sock (0600 root)"]
    tools["ssh, git over SSH<br/>SSH_AUTH_SOCK=/run/ssh-agent.sock"]

    hostagent -- "symlink target, repointed on every up/start/exec" --- link
    link -- "forwarded over vsock" --> route
    route -- "reaches guest at CID 2:22022" --> bridge
    bridge -- "exposes guest socket" --> gsock
    gsock -- "SSH_AUTH_SOCK for" --> tools
```

Why this detour? A socket file bind-mounted into a microVM does not
carry connections, and microsandbox has no agent forwarding (`msb ssh`
does not support stream-local forwarding). vsock host-socket routes are
the building block that remains.

Guest `SSH_AUTH_SOCK` is set as sandbox env at creation. It is also
injected into every `exec` env, after `env_passthrough` and before
`-e`. A host value that leaks through a `SSH_*` passthrough glob cannot
override it.

One live check is still open: does msb re-open the host path per
connection (the symlink trick)? The bridge runs as an s6 service, so it
starts on every boot including `agent-circus start`.

### 4.6 Internal view: `exec` and ACP

```mermaid
flowchart LR
    ed["Editor / ACP client"] -- "ACP stdin/stdout bytes" --> pump
    subgraph mc["agent-circus exec --acp"]
        env["env map:<br/>passthrough -> SSH_AUTH_SOCK -> -e"]
        pump["gateway acp_stream()<br/>byte-faithful pump over exec_stream<br/>(piped stdin), stderr to the log file"]
        trace["TraceSession (optional)<br/>resource samples, transport events,<br/>raw payloads (opt-in)"]
    end
    env -- "computed env" --> pump
    pump -- "exec_stream: &lt;harness&gt;" --> guest["guest harness (e.g. pi-acp)"]
    pump -. "transport events, payloads" .-> trace
```

In ACP mode, stdout carries only ACP bytes. Warnings go to the log
file (`[logging] file`), never to stderr, because ACP clients treat
stderr as an error channel. Fatal errors still print to stderr right
before exit.

## 5. microsandbox facts we rely on

Docs: <https://docs.microsandbox.dev/llms.txt> (index) and
`llms-full.txt`. Bundled msb version: see `uv.lock` (0.8.5 at the time
of writing).

- `--vsock HOST_UNIX_SOCKET:PORT` exposes a host Unix socket to the
  guest at host CID 2 (since v0.6.9, local backend only, port 123
  reserved). agent-circus sets the same route through the SDK `vsock`
  option.
- `--trust-host-cas` (YAML `network.trust_host_cas`) copies all
  trusted host root CAs into the guest at start. It is off by default.
  The exact guest location is unknown (under investigation, §7.1).
  agent-circus does not use the flag any more: it appends the host CA
  bundle to the guest system bundle with a pre-boot rootfs patch.
- `--tls-intercept` makes msb's own inspection CA
  (`~/.microsandbox/tls/ca.{crt,key}`) available in the guest at
  `/.msb/tls/ca.pem`. The `circus-ca-import` service imports it.
- Rootfs patches (`--copy-file`, `--mkdir`, YAML `patches`, including
  `append`) apply before the first boot only.
- DNS: msb intercepts DNS on the host. There are no static records.
  Guest `/etc/hosts` lookups bypass msb's DNS view, so domain-based
  net rules do not match those names (default mode `public,private` is
  IP based).
- `host.microsandbox.internal` reaches the host when the `host`
  network group is allowed.
- `--init auto|<path>` hands PID 1 to a real init. The choice persists
  across restarts for detached sandboxes. With s6-overlay as PID 1,
  `msb stop` waits forever (status `draining`). §4.4 explains why and
  how agent-circus shuts the sandbox down anyway.
- `msb ssh` / `msb ssh serve` give SSH access into a sandbox;
  agent-circus does not use them.

## 6. Feature status

The user verifies msb behavior on a real KVM host. The development
container has no KVM, no docker socket, and no msb runtime. See
`docs/known-issues.md` for problems that live use already found.

| Feature | Status |
|---|---|
| Port forwarding, git worktree mirror, pi/Claude workspace trust | implemented |
| Docker data disk / flat root | implemented, pending live verification |
| Removal of the hard-coded fallback msb version | implemented (`641608a`) |
| SSH agent forwarding | implemented (`b0650bc`). Open live checks: does msb re-open the symlinked host socket per connection, does the entrypoint run again on `msb start` |
| Host entries | implemented (`809068f`) |
| CA certificates (`[msb.network] trust_host_cas`) | implemented, pending live verification |
| Init system (s6-overlay) | implemented, pending live verification (plan-msb-s6.md) |
| Daemons (`[[daemons]]`, runtime s6 services) | implemented, pending live verification |
| Central proxy (`agent-circus proxy`, guest `circus-router`, `agent-circus urls`) | implemented, pending live verification |
| Dashboard (`http://localhost:7700/`, `agent-circus dashboard`, `_circus` status endpoint) | implemented, pending live verification |
| Browser shell (`agent-circus proxy --shell`, `/api/shell`, vendored xterm.js) | implemented, pending live verification |

The table lists the bigger features. Newer commands (`init`, `doctor`,
`logs`, `volumes`, `hooks`) follow the same pattern: implemented and
unit-tested on the host, verified in live use as they get used. Update
this table when a live verification resolves.

## 7. Work in progress

### 7.1 CA certificates

Implemented via `[msb.network] trust_host_cas`: msb copies every CA
that the host trusts into the sandbox at creation. See
[CA Certificates](docs/networking.md#ca-certificates) in the
documentation.

### 7.2 Init system

Implemented. See `plan-msb-s6.md`.

## 8. Conventions and working rules

- Run everything through uv: `uv run pytest`, `uv run ruff check`,
  `uv run ruff format --check`, `uv run ty check`. All must pass before
  a commit.
- Commits: Conventional Commits with scope (`feat(agent-circus): ...`),
  imperative subject under 60 characters, exactly one short description
  paragraph, no AI or tool credit footers, and unsigned
  (`git commit --no-gpg-sign`). One feature or fix per commit. Stage
  only related files. See `AGENTS.md`.
- Docstrings in Sphinx style (`:param:`, `:returns:`, `:raises:`). Type
  hints everywhere. Call out shortcuts explicitly.
- Tests: `tests/test_<feature>_<scenario>.py`, functions
  `test_<action>_<expected_outcome>`. CLI tests patch `cli_module`
  (the gateway -> `CallsGateway` in `tests/conftest.py`,
  `resolve_msb_binary`, `check_version`) and use
  `typer.testing.CliRunner`. The suite is isolated from the ambient
  user config. `tests/test_direct_binary_calls.py` fails when a module
  outside the allowlist runs the `msb` binary.
- Guest shell scripts built in Python receive data as positional
  arguments (`sh -c SCRIPT sh ARG`), never by string interpolation.
  Test them by running the script locally against temp files.

## 9. Lessons learned

- `os.path.realpath()` on a symlink follows it. The SSH loop check
  compared `realpath(link)` and failed on every refresh after the
  first. Compare with only the parent directory resolved
  (`_resolve_parent`).
- Shell `printf "%s" "$block"` drops nothing, but callers easily lose
  the trailing newline. Let the guest script add it (`printf "%s\n"`).
  Otherwise the end marker of the hosts block gets glued to the last
  entry.
- msb flags and JSON schemas change between releases (msb is beta).
  Parsers of the inspect output (the saved config through the gateway,
  and the remaining direct `msb inspect` read) are defensive and treat
  unknown shapes as "cannot verify" instead of reporting drift.
- Things that look like host paths inside copied config files (for
  example `IdentityFile`, `UseKeychain` in `~/.ssh/config`) may not
  work in a Linux guest. Document instead of rewriting user files.

## 10. Branches and releases

| Branch | Content | Versions | Tags | Published to |
|---|---|---|---|---|
| `v1` | Docker/Podman implementation, security updates only | `1.0.x` | `v1.0.x` | PyPI |
| `v2` | Microsandbox implementation with the 2.x local image build, fixes only (starts from `main` at `v2.1.0`) | `2.Y.Z`, `2.Y.ZrcN` | `v2.1.1`, ... | PyPI |
| `develop` | Work for the next 3.x release, not yet battle-tested | `3.Y.ZaN`, `bN`, `rcN` | `v3.1.0rc1`, ... | PyPI, as pre-release |
| `main` | Stable 3.x releases | `3.Y.Z` | `v3.Y.Z` | PyPI |

A fix raises `PATCH`, a backward-compatible feature raises `MINOR`, a
breaking change raises `MAJOR`. Pre-releases come from `develop` and
go to PyPI as pre-releases. Stable releases come from `main`. A
maintenance branch `vN` (`v1`, `v2`) releases only `N.Y.Z` versions.
From `v2` on, the publish workflow accepts a tag from a maintenance
branch only if the branch number matches the major version of the tag.
TestPyPI is a manual dry run only. Fixes for the maintenance lines are
cherry-picked by hand, and nothing merges from `develop` or `main` into
a maintenance branch after it starts. `develop` is merged into `main`
when a release candidate worked in daily use without blocking bugs. The
maintainer decides how long this test period is. Base image releases
(`base-v*`) can come from `develop` or `main`; the base image has its
own version (see `images/base/README.md`).
