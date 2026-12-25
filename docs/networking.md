# Networking and Services

This page describes the network of the sandbox, port forwarding, daemons, the central proxy, host entries, and CA certificates.

## Networking

By default, a sandbox starts with `--net "public,private"`. This gives the
sandbox unrestricted network access, which the Docker engine in the guest
needs to pull images. Your model API endpoints and MCP servers are reachable
through this profile.

agent-circus does not yet translate a network policy into msb network rules.
Until that feature exists, treat the default as an open profile and keep
sensitive host services outside the reach of the sandbox.

### Port Forwarding

Use the `[[port_forwards]]` array to publish a guest port on the host, for
example to reach a dev server, a debugger, or an MCP server that the agent
starts inside the sandbox:

``` toml
[[port_forwards]]
container_port = 3333
# host_port = 3333      # default: container_port
# host = "127.0.0.1"    # default: loopback only
# protocol = "tcp"      # or "udp"
```

The `service` field is accepted but ignored:
agent-circus runs one sandbox per workspace, so there is nothing to select a
service from. `guest_port` is accepted as an alias for `container_port`.

Forwarded ports bind to `127.0.0.1` on the host by default — the same
default msb itself uses. Set `host = "0.0.0.0"` only when the service should
be reachable from other machines on your network. The process inside the
sandbox must bind to `0.0.0.0` or the guest network interface; a server
bound to `127.0.0.1` inside the guest is not reachable through the forward.
Servers differ in how they opt in, for example:

``` shell
opencode serve --hostname 0.0.0.0 --port 4096
```

Port mappings are fixed when the sandbox is created. `msb start` and `msb
modify` cannot change them. When `up` reuses an existing sandbox whose
mappings differ from the configuration, agent-circus prints a warning. Remove
and re-create the sandbox to apply the new ports:

``` shell
agent-circus rm -f
agent-circus up
```

If a forwarded port does not answer from the host with `Empty reply from
server` (or hangs), the service inside the sandbox most likely bound to the
guest loopback interface (`127.0.0.1`) instead of all interfaces. The
forward targets the guest network interface, so it cannot reach a
loopback-bound server. Restart the service bound to `0.0.0.0` in the guest,
for example `opencode serve --hostname 0.0.0.0 --port <port>`. If that does
not help, check whether another process
on the host holds the port. agent-circus probes every configured host port
before booting and fails with the conflicting `host:port -> guest/protocol`
mapping when it is already bound (for example by a second VM); the probe is
best-effort, so msb may still report a conflict grabbed between probe and
boot.

agent-circus adds one extra port forward at sandbox creation: the router
forward. It publishes the guest's HTTP router on a free host port
(guest port 7780; see [Central Proxy](#central-proxy)). It appears in
`agent-circus ps` like any other forward. Guest port 7780 is reserved: do
not use it for a daemon or a `[[port_forwards]]` entry (agent-circus
rejects a TCP forward to 7780). When `up` starts a stopped sandbox whose
router host port was taken by another process in the meantime, agent-circus
prints a warning; the sandbox then needs a re-creation.

A daemon is a long-running process that agent-circus starts and supervises
in the sandbox, for example a web interface of a harness or a dev server.
Without daemons, you start such a process by hand in a shell
(`agent-circus exec -- bash`) and it stops when the shell ends. You define
daemons in `.agent-circus/config.toml`, and agent-circus starts them on every
boot. An enabled harness can also bring daemons from its `harness.toml` (see
[Daemons in a Harness](harnesses.md#daemons-in-a-harness)).

A project `[[daemons]]` entry with the same name replaces the harness
daemon, including all fields. To change the port or turn a harness daemon
off, add a project entry with the same name and the new port or
`autostart = false`. Two enabled harnesses must not declare a daemon with
the same name. A harness daemon must not use the port of another daemon.

The sandbox image runs the process supervisor s6 as PID 1 (see
[How It Works](basics.md#how-it-works)). agent-circus registers every daemon as an s6
service. s6 restarts a daemon when it exits, and stops it with SIGTERM
when the sandbox stops. The image's own s6 services (the Docker engine,
the SSH agent bridge) are not daemons; you do not configure them.

### OpenCode Web Interface

This example runs the OpenCode server in the sandbox and makes it
reachable from the host browser at
`http://opencode-web.<sandbox>.localhost:7700/` through the
[central proxy](#central-proxy):

``` toml
[[daemons]]
name = "opencode-web"
command = ["opencode", "serve", "--port", "4096"]
port = 4096
env_passthrough = ["OPENCODE_PASSWORD"]
```

- No `[[port_forwards]]` entry is needed. A daemon with a `port` is
  exposed through the central proxy by default, and the daemon can bind
  to `127.0.0.1` in the guest; the router reaches it there.
- OpenCode always requires a login: user `opencode` and a password.
  `env_passthrough` reads the password from `OPENCODE_PASSWORD` in your
  host shell. The variable must be set; otherwise agent-circus registers no
  daemon at all and prints a warning.
- Without the `env_passthrough` line, OpenCode makes up a new password at
  every start, including restarts after a crash. Read it with
  `agent-circus daemon logs opencode-web | grep 'server password'`. The
  password then stays in plain text in the daemon log.
- Do not put the password in `env`: `config.toml` is often in Git.
- A direct `[[port_forwards]]` entry still works as before, for example
  when a client needs a fixed host port. An exposed daemon then shows
  both URLs (`agent-circus urls`).

### Daemon Settings

| Field | Default | Meaning |
| --- | --- | --- |
| `name` | (required) | Unique name: lowercase letters, digits and `-`, at most 40 characters |
| `command` | (required) | Command and arguments, as a list. No shell runs it; use `["sh", "-c", "..."]` for shell syntax. |
| `autostart` | `true` | Start the daemon on every boot. With `false`, start it with `agent-circus daemon start`. |
| `port` | none | Guest TCP port. agent-circus waits up to 30 seconds for it after a start, and shows the URL. |
| `expose` | `true` | Route the port through the central proxy (only effective with a `port`). |
| `workdir` | the `[agent]` workdir | Guest working directory |
| `env` | none | Extra environment variables |
| `env_passthrough` | none | Host environment variables, with the same patterns as the top-level `env_passthrough` |

A daemon also gets the variables of the top-level `env_passthrough`, and
`SSH_AUTH_SOCK` when SSH agent forwarding is on. `env` wins over both.

`HOME` defaults to `/root` (the guest runs as root). s6 daemons inherit
the VM boot environment, which does not reliably carry `HOME`; without
it, harnesses such as OpenCode cannot find their config below
`~/.config` and fall back to their defaults. Set `HOME` in `env` to
override it.

Values of `env` that contain `$` are guest shell words: agent-circus
expands the references when the daemon starts, against the daemon's
environment (see ["Dollar References"](configuration.md#dollar-references)).
`env_passthrough` values never expand. Before agent-circus supported `$`
references, such values stayed literal.

### Commands

``` shell
agent-circus daemons                    # list daemons: state, PID, uptime, URL
agent-circus daemon start opencode-web  # start a stopped or failed daemon
agent-circus daemon stop opencode-web   # stop it until the next start or boot
agent-circus daemon restart opencode-web
agent-circus daemon logs opencode-web       # last 100 lines
agent-circus daemon logs -f -n 20 opencode-web  # follow new lines
```

`up` and `start` register the daemons from the configuration. `up` also
applies configuration changes to a sandbox that is already running: it
adds new daemons, updates changed ones and removes deleted ones. A changed
daemon keeps running with its old settings until you restart it with
`agent-circus daemon restart`. When you delete the last daemon from the
configuration, it keeps running until the sandbox stops. `agent-circus exec`
does not register daemons.

The `STATE` column of `agent-circus daemons` shows one of these values:

| State | Meaning |
| --- | --- |
| `running` | The process runs. |
| `starting` | s6 starts or restarts the process. |
| `stopping` | The process got SIGTERM and has not exited yet. |
| `stopped` | The daemon is stopped (`daemon stop`, or `autostart = false`). |
| `failed` | The daemon exited 5 times within 60 seconds, and s6 stopped restarting it. Read the log, fix the cause, then run `agent-circus daemon start`. |
| `not registered` | The daemon is in the configuration but not in the sandbox. Run `agent-circus up`. |

The logs are in the guest at `/var/log/circus-daemons/<name>/current`.
They keep the daemon's stdout and stderr, with a timestamp per line, and
survive a restart of the sandbox. s6 rotates them at 1 MB and keeps 10 old
files. `agent-circus daemon logs <name>` reads them; `agent-circus logs`
shows all daemon logs together with the other sandbox logs (see
[Logs](operations.md#logs)).

### Daemon Secrets

`agent-circus exec` passes variables to one process, and they are gone when
it ends. A daemon is started by s6, and s6 restarts it after a crash, so
the variables must be stored in the guest. agent-circus therefore writes the
environment of each daemon (`env`, `env_passthrough`, the top-level
`env_passthrough`, and `[env]`) to a file in the guest:

- The file is `/run/circus-daemons/<name>/env.sh`. `/run/circus-daemons` is
  a separate tmpfs (memory only) that only root can read. The values do not
  reach the disk of the sandbox, and they are gone when the sandbox stops.
  agent-circus writes them again at the next `up` or `start`.
- Every process that runs as root in the sandbox can read the file. All
  commands in the sandbox run as root, including the agents. An agent can
  therefore read the secrets of every daemon, the same as it can read the
  secrets of its own environment.
- While agent-circus registers the daemons, the values are on the command
  line of the `msb` process on the host, the same as for
  `agent-circus exec -e`.

Give a daemon only the secrets it needs.

### Limitations of Daemons

- Daemons need s6-overlay as PID 1. A custom image without s6 (see
  [Images](basics.md#images)) cannot run daemons; agent-circus prints a warning and
  boots the sandbox without them.
- `port` only checks TCP on `127.0.0.1` in the guest.
- A daemon runs as root, like every other command in the sandbox.

## Central Proxy

The central proxy reaches every web daemon of every sandbox at one host
port, by name. You do not need a `[[port_forwards]]` entry per daemon,
there is no host port clash between sandboxes, and adding a daemon later
does not need a re-creation of the sandbox:

``` text
http://<daemon>.<sandbox>.localhost:7700/
e.g. http://opencode-web.agents-myproject.localhost:7700/
```

Browsers, Chrome, Firefox and curl resolve `*.localhost` names to the
loopback interface, so the URL works without an `/etc/hosts` entry. Other
clients may need one.

### How it works

``` mermaid
flowchart LR
    A["🌐<br/>browser<br/>/ curl"]
    B["agent-circus<br/>proxy<br/><i>on the host</i>"]
    F["msb<br/>port forward"]
    R["circus-router<br/><i>in the guest</i>"]
    D["📦<br/>daemon"]
    A -- "http://opencode-web.agents-foo.localhost:7700/" --> B
    B -- "accepts only *.localhost names<br/>finds the router host port<br/>via msb inspect (cached 5 s)" --> F
    F -- "127.0.0.1:auto-picked port<br/>to guest :7780<br/>(one per sandbox, added at creation)" --> R
    R -- "looks up the first Host label<br/>in routes.json, e.g. opencode-web: 4096" --> D
```

agent-circus rewrites the routes file on every `up`, so new or changed
daemons need no re-creation. Only the router port itself is fixed at
sandbox creation.

### Daemon Lookup

How the proxy and the router find the daemon for one request:

``` mermaid
sequenceDiagram
    autonumber
    participant B as browser
    participant P as agent-circus proxy (host)
    participant M as msb
    participant R as circus-router (guest)
    participant D as daemon (guest)

    B->>P: GET, Host: opencode-web.agents-foo.localhost
    P->>P: split Host into daemon + sandbox names
    P->>M: msb inspect agents-foo
    M-->>P: ports, incl. the router forward 127.0.0.1:56263 -> 7780
    Note over P: cached for 5 seconds
    P->>R: connect to the router forward, replay the head
    R->>R: first Host label -> routes.json
    R->>D: connect to 127.0.0.1:4096 in the guest
    D-->>R: response
    R-->>P: response
    P-->>B: response
    Note over B,D: from here on: raw bytes both ways<br/>(WebSockets, SSE, streaming)
```

The two halves split the name between them. The proxy resolves the
sandbox name through msb's own metadata (`msb inspect`); the guest
router resolves the daemon name through the routes file. Neither reads
your configuration at request time.

If a step fails, you get a distinct error: unknown sandbox gives 404
from the proxy, a sandbox without the router forward gives 502, an
unknown daemon name gives 404 from the guest router, and a closed
daemon port gives 502 from the guest router.

### Using the proxy

Start the proxy in a terminal (a foreground process; you start it once
per login session):

``` shell
agent-circus proxy
agent-circus proxy --port 7701        # or: AGENT_CIRCUS_PROXY_PORT=7701
agent-circus proxy --shell            # also allow browser shells (see below)
```

The proxy port is not a config file key. The order is: `--port`, then
`AGENT_CIRCUS_PROXY_PORT`, then `7700`.

To keep the proxy running in the background, see
[Run as a systemd user service](#run-as-a-systemd-user-service).

List the URLs of this workspace's exposed daemons:

``` shell
agent-circus urls                     # table with NAME, PORT, URL, DIRECT
agent-circus urls --format json       # machine-readable, notes on stderr
```

The proxy binds to `127.0.0.1` and `[::1]` only, never to a wildcard
address. It accepts only `*.localhost` host names; any other name (for
example a foreign domain that resolves to `127.0.0.1`) gets HTTP 421
with a pointer to the dashboard. This is a DNS rebinding guard.

To stop a daemon from being reachable through the proxy, set
`expose = false` on its `[[daemons]]` entry. A daemon without a
`port` is never exposed.

### Run as a systemd user service

The proxy is a foreground process. A systemd **user service** keeps it
running in the background, starts it at login, and restarts it when it
crashes. No root rights are needed; the service runs as your user.

Start without `--shell`. The dashboard works, browser shells stay off:

``` ini
# ~/.config/systemd/user/agent-circus-proxy.service
[Unit]
Description=agent-circus central proxy

[Service]
ExecStart=%h/.local/bin/agent-circus proxy --workspace %h/devel/myproject
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
```

Notes on the unit file:

- `ExecStart` needs the **absolute path** of the `agent-circus` program
  (`command -v agent-circus`). A user service does not read your shell
  profile, so `PATH` is minimal. agent-circus then finds the `msb`
  binary through `MSB_PATH`, `binary` in your config, the bundled
  microsandbox install, or `PATH`; set `binary` in the config when in
  doubt. `MSB_PATH` and `binary` together must name the same file.
- `--workspace` points at the workspace whose sandbox URLs you want
  (any directory with an `agent-circus.toml`). The proxy serves **all**
  sandboxes of your user, not only this workspace's one; the workspace
  only picks the config.
- `%h` is your home directory. Use it instead of `~`: systemd does not
  expand `~` in `ExecStart`.
- Set the port with `Environment=AGENT_CIRCUS_PROXY_PORT=7701`, or add
  `--port 7701` to the command line.

Enable and start it:

``` shell
systemctl --user daemon-reload
systemctl --user enable --now agent-circus-proxy.service
journalctl --user -u agent-circus-proxy -f      # follow the logs
```

The service starts at your next login. To start it at **boot**, before
you log in, run once:

``` shell
loginctl enable-linger
```

#### With shell support

Add `--shell` to the `ExecStart` line. The token file then lives under
`$XDG_RUNTIME_DIR/agent-circus/shell-token`. systemd sets
`XDG_RUNTIME_DIR` to `/run/user/<uid>` for the service, so the token
lands in the same file your terminal sessions use; it is removed at
reboot, and the service creates a new one at the next start.

Two things change when the proxy runs under systemd instead of your
terminal:

- The proxy process owns no terminal, so read the dashboard URL with
  the token from the logs (`journalctl --user -u agent-circus-proxy`), or
  run `agent-circus dashboard` in any terminal; it reads the same token
  file and prints the full URL. Rotate the token by deleting the file
  and running `systemctl --user restart agent-circus-proxy`.
- Browser shells read `[env]`, `env_passthrough` and `SSH_AUTH_SOCK`
  from the **environment of the proxy process**. A systemd service
  does not have your login shell's environment. Pass every variable a
  shell needs in the unit, for example:

  ``` ini
  EnvironmentFile=%h/.config/agent-circus/proxy.env
  Environment=SSH_AUTH_SOCK=%t/ssh-agent.socket
  ```

  Keep `proxy.env` mode 0600; it holds secrets.

The shell token lets anyone who holds it open a shell in every running
sandbox of your user. A long-running service holds it for a long time;
weigh this against the short-lived terminal run described in
[Browser Shell](#browser-shell).

### Dashboard

While the proxy runs, it serves a live dashboard on the same port:

``` shell
agent-circus proxy
# Dashboard: http://localhost:7700/
agent-circus dashboard               # print the URL and open the browser
agent-circus dashboard --no-browser  # only print the URL
agent-circus dashboard --here        # open this workspace's sandbox detail view
```

The overview shows the projects as a **list** (one row per project:
state, daemon counts, problem icons, active connections, a small
traffic sparkline and the age). A click anywhere on a row opens the
project's detail view. A **List | Cards** switch brings back the card
layout; the choice is remembered. The filter input and the
`show stopped` checkbox work in both layouts. The dashboard shows
agent-circus projects only; plain Microsandbox VMs are not collected
and cannot be revealed.

The **detail view** (`#/sandbox/<name>`) shows everything about one
project: state, age, workspace, router state, fix hints, a full daemon
table with proxy links and log buttons, this project's own traffic and
connections, and the published ports. The address can be bookmarked;
the browser back button returns to the list.

The page shows, refreshed every few seconds:

- every agent-circus project: state, age, workspace path and published
  ports (plain Microsandbox VMs are not listed);
- every daemon in every running sandbox: s6 state, uptime, port, whether
  the port answers, and a clickable proxy URL;
- every connection through the proxy: active ones, recent ones (the
  first request line and response status of each connection), per-route
  totals and a traffic sparkline for the last 10 minutes;
- a fix hint with a copyable command for every problem it finds.

Daemon details come from the running guest, so a stopped sandbox shows
no daemons. Sandboxes with a router from before this feature show
"outdated"; run `agent-circus up` once in that workspace to update it.

The dashboard counts **connections, not requests**: the proxy routes per
connection, so a page load that reuses one keep-alive connection counts
once. Only the first request and the first response status of each
connection are recorded.

Privacy: the connection log stores the method and the path, never the
query string (it may contain tokens), and never headers or bodies.
Dashboard requests themselves are not logged. All data lives in the
proxy's memory and is lost when the proxy exits.

Traffic is tracked per sandbox: each sandbox keeps its own last 100
connections and its own 10-minute series, so a busy sandbox cannot
push a quiet sandbox's connections out of the view. The proxy tracks
at most 64 sandboxes and forgets the least recently used one first;
an evicted sandbox loses its traffic history until new traffic
arrives.

The dashboard is read-only; it never changes anything. Every problem it
finds comes with a copyable command:

| Problem | Command |
|---|---|
| Sandbox is stopped | `agent-circus up` |
| Created without the router port | `agent-circus rm -f && agent-circus up` |
| Router does not answer | `agent-circus up` |
| Router older than agent-circus | `agent-circus up` |
| Daemon failed (crash limit) | `agent-circus daemon restart <name>` |
| Daemon runs but port is closed | `agent-circus daemon logs <name>` |
| Daemon is stopped | `agent-circus daemon start <name>` |
| msb reports no metrics for the sandbox ([known issue](known-issues.md#no-resource-metrics-after-a-host-suspend)) | `agent-circus stop && agent-circus start` |

Security: the dashboard answers only on the loopback names
(`localhost`, `127.0.0.1`, `[::1]`), is read-only, and is served with a
strict Content-Security-Policy (no inline script, same-origin
resources only). Every local process that can open the page can read
it — the same exposure as `msb list`. The log viewer shows the same
data as `agent-circus daemon logs`, including any secrets a daemon
prints (for example a generated password).

### Browser Shell

The dashboard can open an interactive shell in a running sandbox, in a
browser tab. It is **off by default**. Turn it on for one proxy run:

``` shell
agent-circus proxy --shell
```

There is no config key and no environment variable for it: one
explicit flag is easy to audit, and a forgotten config line cannot
turn the shell on.

What runs: the same as `agent-circus exec -- bash` in the sandbox's
workspace (`sh` when the guest has no bash). The workspace config is
read again for every new shell, so `[env]`, `env_passthrough` and
`SSH_AUTH_SOCK` apply as in `exec`, and config edits apply to the
next shell. One difference to a terminal: `env_passthrough` values
come from the environment of the terminal where `agent-circus proxy
--shell` was started, so start it where your API keys are set. A
missing required variable gives a clear error in the page.

The token: the shell is guarded by a secret token in
`$XDG_RUNTIME_DIR/agent-circus/shell-token` (else
`~/.local/state/agent-circus/shell-token`), a file only your user can
read. `agent-circus proxy --shell` prints the dashboard URL with the
token in the address fragment, and `agent-circus dashboard` adds it the
same way; the browser stores it and strips it from the address at
once (a fragment is never sent to a server). Each browser needs the
token once. To rotate it: delete the file and restart the proxy.

**Anyone with the token can open a shell in every running sandbox of
your user.** The page is a terminal into a VM with a read-write
workspace and possibly SSH agent forwarding. The proxy also checks
the Origin header, accepts loopback host names only, allows at most 8
shells at the same time, and prints one audit line per shell in its
terminal (`shell opened: …` / `shell closed: …`). The page itself is
read-only otherwise; the shell is the only feature that executes
something.

Handling: Ctrl+Shift+C / Ctrl+Shift+V copy and paste (on macOS
Cmd+C/Cmd+V work as usual), A+ / A− change the font size, and
Reconnect starts a new shell. After the shell ends, the Reconnect
button shows in the message below the top bar, and Enter in the
terminal does the same. The **Theme** menu in the shell's top
bar picks the terminal colors; **Auto** follows the dashboard's
light/dark Theme button. The browser remembers the choice for all
shells. Available themes: agent-circus light and dark, Modus Operandi,
Modus Operandi Tinted, Modus Vivendi, Modus Vivendi Tinted, Catppuccin
Latte and Mocha, Dracula, Gruvbox Light and Dark, Nord, Solarized
Light and Dark. Only the color values are taken from these projects;
each theme in `shell-themes.js` names its source. Closing the tab ends
the shell; there is no detach. Run long jobs in `tmux` inside the
guest.

Known limits of the shell: a sandbox whose workspace directory is gone
or unknown cannot get a browser shell (use `agent-circus exec` in a
terminal); `bash` starts as a non-login interactive shell, so profile
scripts that only run for login shells do not run; window resizing
depends on msb reading the new size after `SIGWINCH` (if it does not,
"Reconnect" picks up the current size); passthrough values are
visible in the host process list while a shell runs, as with
`agent-circus exec` today; the shell page needs
`style-src 'unsafe-inline'` for xterm.js, but scripts stay restricted
to the same origin; the two agent-circus themes use xterm's default ANSI
colors, which are hard to read on the light background for yellow and
white text (pick Modus Operandi for a light theme with tuned ANSI
colors); Solarized has a lower text contrast (about 4.1:1 in Solarized
Light) by design.

### Remote Access Through a Reverse Proxy

The `agent-circus proxy` command has a `--public-url` option. The option
names the address under which a reverse proxy on the same host serves
the proxy. Example: `https://circus.example.ts.net`. The proxy then
also answers to this host name for the dashboard and the shell. The
option `--public-daemons` also publishes the daemon names
`<daemon>.<sandbox>.<public host name>`. Use `--public-daemons` only
with a reverse proxy that serves these names. That needs wildcard DNS
and certificates. The proxy itself still listens on the loopback only.
The reverse proxy on the same host does TLS and authenticates every
request. agent-circus does no authentication.

> **Warning:** Everyone who passes the reverse proxy can read all
> sandbox logs and use every exposed daemon. With `--shell` and the
> token, they can run commands in every running sandbox. Do not use a
> reverse proxy without authentication. Do not turn on Tailscale
> Funnel for this host name. Funnel makes the name public on the
> internet.

#### Dashboard and shell with tailscale serve

Do these steps on the host that runs agent-circus:

1. Turn on HTTPS certificates for your tailnet. Open the admin console
   of Tailscale, go to the DNS page, and turn on "HTTPS
   Certificates". Turn on MagicDNS too.
2. Run `sudo tailscale set --operator=$USER` one time. After this,
   `tailscale serve` needs no `sudo`.
3. Print the public URL:

   ```shell
   echo "https://$(tailscale status --json | jq -r '.Self.DNSName' | sed 's/\.$//')"
   ```

   The command needs `jq`. It removes the trailing dot of the DNS
   name, because `--public-url` does not accept a trailing dot.
4. Start the proxy. Replace `<URL>` with the URL from step 3:

   ```shell
   agent-circus proxy --shell --public-url "<URL>"
   ```

5. Serve the proxy port:

   ```shell
   tailscale serve --bg 7700
   ```

6. Make sure that the setup works: `tailscale serve status`.

If the browser shows "Secure Connection Failed", the tailnet has no
HTTPS certificates yet. In that case, `tailscale cert <name>` reports
"your Tailscale account does not support getting TLS certs". The first
certificate can take a short time.

`tailscale serve status` shows the current configuration. The command
`tailscale serve --https=443 off` removes the entry for port 443.
`tailscale serve reset` removes every entry.

Enabling HTTPS certificates puts the machine name and the tailnet name
into the public Certificate Transparency logs.

`tailscale serve` gives a certificate for the machine name only.
Daemon names need a wildcard name, so `--public-daemons` does not work
with `tailscale serve` alone. Without `--public-daemons`, a remote
browser sees no "open" link for daemons. The footer of the dashboard
shows `public: <public URL>`. The access rules of the tailnet decide
who can connect. For daemon names, use Caddy or Traefik (see the
subsections "Caddy" and "Traefik" below). Or run a daemon on its own
port (see the next subsection).

#### Daemons on their own port with tailscale serve

A daemon can also run on its own host port, and `tailscale serve` can
publish that port alone. This section describes the tested recipe for
the OpenCode web interface. The section "OpenCode Web Interface"
explains the password handling.

Put this into `.agent-circus/config.toml`:

```toml
[[daemons]]
name = "opencode-web"
command = ["opencode", "serve", "--hostname", "0.0.0.0", "--port", "4096"]
port = 4096
env_passthrough = ["OPENCODE_PASSWORD"]

[[port_forwards]]
container_port = 4096
host_port = 4096
```

A new port forward needs a re-created sandbox. Run
`agent-circus rm -f && agent-circus up`.

Then publish the port:

```shell
tailscale serve --bg --https=8443 http://127.0.0.1:4096
```

Open `https://<machine>.<tailnet>.ts.net:8443/` and log in as user
`opencode` with the password in `OPENCODE_PASSWORD`.

Know these limits:

- The traffic does not pass the agent-circus proxy. Its host and
  origin checks do not apply. The port is reachable only in the
  tailnet, and OpenCode asks for its own password. So the password
  must be strong.
- Each daemon needs its own host port and its own `tailscale serve`
  entry. Two projects cannot use the same host port.
- The dashboard shows no "open" link for this daemon. The forward
  shows as `127.0.0.1:4096->4096/tcp` in the sandbox card.

#### Certificates for daemon names

A TLS wildcard name covers exactly one label. The name
`*.circus.example.com` covers `agents-foo.circus.example.com`, but not
`web.agents-foo.circus.example.com`. A daemon URL has two labels in
front of the public host name. So each sandbox needs its own wildcard
name: `*.agents-<project>.circus.example.com`.

There are two ways to get the certificates.

A private certificate authority (CA) issues the certificates. Examples
are the internal CA of Caddy, or `mkcert`. No name leaves your
network. Each device that opens the dashboard must trust the root
certificate of the CA.

A public CA issues the certificates through ACME, the protocol of
Let's Encrypt. A wildcard name needs the DNS challenge. In the DNS
challenge, the reverse proxy proves control of the domain with a DNS
record. The host does not have to be reachable from the internet. The
reverse proxy needs an API token of the DNS provider. Every name in a
public certificate goes into the public Certificate Transparency
logs. So each sandbox name, and with it each project name, becomes
public.

The public host name and the wildcard names must resolve to the
Tailscale address of the host. Use a DNS record in your own domain, or
the split DNS feature of Tailscale.

Use a private CA. Use a public CA only if a device cannot trust a
private root certificate and the project names are not secret.

#### Caddy

These examples are a starting point. Adapt the names, the addresses,
and the authentication to your network.

The private CA variant:

```caddyfile
circus.example.internal, *.agents-myproject.circus.example.internal {
    bind 100.64.0.10
    tls internal
    reverse_proxy 127.0.0.1:7700
}
```

- `100.64.0.10` is the Tailscale address of the host. `bind` keeps
  Caddy off the other networks.
- Add one `*.agents-<project>.circus.example.internal` name for each
  sandbox with daemons.
- `tls internal` makes Caddy issue the certificates from its own CA.
  The root certificate is in
  `~/.local/share/caddy/pki/authorities/local/root.crt` of the user
  that runs Caddy. Install this file as a trusted root on each device.

The public CA variant:

```caddyfile
circus.example.com, *.agents-myproject.circus.example.com {
    bind 100.64.0.10
    tls {
        dns cloudflare {env.CLOUDFLARE_API_TOKEN}
    }
    reverse_proxy 127.0.0.1:7700
}
```

- The `dns` line turns on the DNS challenge. The DNS provider module
  (here `cloudflare`) is not in the standard Caddy program. Build
  Caddy with the module of your DNS provider, for example with
  `xcaddy build --with github.com/caddy-dns/cloudflare`.
- Every name in the certificate goes into the public Certificate
  Transparency logs. See "Certificates for daemon names".

Then start the proxy with
`agent-circus proxy --public-url https://circus.example.internal --public-daemons`
(or `.com` for the public variant).

#### Traefik

These examples are a starting point. Adapt the names, the addresses,
and the authentication to your network. The examples use Traefik v3
and the file provider.

The static configuration:

```yaml
# traefik.yml (static configuration)
entryPoints:
  websecure:
    address: "100.64.0.10:443"
providers:
  file:
    filename: /etc/traefik/dynamic.yml
certificatesResolvers:
  public:
    acme:
      email: admin@example.com
      storage: /var/lib/traefik/acme.json
      dnsChallenge:
        provider: cloudflare
```

The dynamic configuration:

```yaml
# dynamic.yml (dynamic configuration)
http:
  routers:
    circus:
      rule: 'Host(`circus.example.com`) || HostRegexp(`^[a-z0-9-]+\.[a-z0-9-]+\.circus\.example\.com$`)'
      entryPoints: [websecure]
      service: circus
      tls:
        certResolver: public
        domains:
          - main: circus.example.com
            sans:
              - "*.agents-myproject.circus.example.com"
  services:
    circus:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:7700"
```

- The entry point listens only on the Tailscale address `100.64.0.10`.
- `certificatesResolvers.public` gets certificates from Let's Encrypt
  through the DNS challenge. Traefik reads the API token of the DNS
  provider from an environment variable, for Cloudflare
  `CF_DNS_API_TOKEN`.
- `domains` lists the names of the certificate. Add one
  `*.agents-<project>.circus.example.com` name for each sandbox with
  daemons.
- The `rule` sends the public host name and all daemon names to the
  agent-circus proxy.
- Every name in the certificate goes into the public Certificate
  Transparency logs. See "Certificates for daemon names".

Traefik has no CA of its own. For a private CA, make a certificate
with a private CA, for example with `mkcert`:

```shell
mkcert -cert-file circus.crt -key-file circus.key \
  circus.example.internal '*.agents-myproject.circus.example.internal'
```

Then remove the `certificatesResolvers` block from the static
configuration. In the dynamic configuration, remove `certResolver` and
`domains` (keep `tls: {}`), use the `.internal` names in the `rule`,
and add:

```yaml
tls:
  certificates:
    - certFile: /etc/traefik/certs/circus.crt
      keyFile: /etc/traefik/certs/circus.key
```

`mkcert -CAROOT` prints the directory of the root certificate
(`rootCA.pem`). Install this file as a trusted root on each device. Do
not copy `rootCA-key.pem` to other devices. With this key, anyone can
make certificates that the devices trust.

Then start the proxy with
`agent-circus proxy --public-url https://circus.example.com --public-daemons`
(or the `.internal` names for the private CA variant).

To add a login in front of agent-circus, use the `forward_auth`
directive of Caddy or the `forwardAuth` middleware of Traefik with an
authentication server, for example Authelia.

#### Rules

- The reverse proxy must keep the `Host` header. If it sends
  `127.0.0.1:7700`, the dashboard and the shell still work, but daemon
  URLs do not. Remote browsers then also get the `localhost` links of
  the daemons, which do not work on their device.
- The public URL has no path. `https://host/agent-circus/` does not
  work.
- The shell still needs the token. The proxy prints a URL with the
  token as `Public dashboard: https://.../#token=...`.
- Shell audit lines show the address of the reverse proxy, not the
  address of the remote browser.
- Dev servers with a strict host allow-list (for example Vite
  `server.allowedHosts`) must allow the public daemon names.
- Use `--public-daemons` only if the reverse proxy serves the daemon
  names. Otherwise the proxy accepts names that nobody can reach, and
  the dashboard shows links that do not work.
- The proxy routes per connection. A reverse proxy keeps idle
  connections to the proxy and reuses them for other host names. So
  the proxy adds `Connection: close` to the first response on each
  connection for a public daemon name. The reverse proxy must obey
  this header. Caddy, Traefik, and `tailscale serve` obey it.
- Daemon pages run code from the guest on subdomains of the public
  host name. Such a page can set cookies for the public host name and
  its subdomains. If the reverse proxy uses a login cookie, make sure
  that a cookie from a daemon page cannot replace it. For example,
  give the login server its own host name outside the public host
  name.
- There is no configuration key and no environment variable for
  `--public-url`. Add the option to the `ExecStart` line of the
  systemd service (see "Run as a systemd user service").

### Known limits

- Routing happens per connection, not per request. After the first
  request head, the proxy and the router only copy bytes (this is what
  makes WebSockets, SSE and streaming responses work). A client that
  reuses one keep-alive connection for a different host name stays on
  the first backend; browsers do not do this over plain HTTP/1.1.
  Reverse proxies do this. For this reason, a response for a public
  daemon name always closes its connection (see
  [Remote Access Through a Reverse Proxy](#remote-access-through-a-reverse-proxy)).
- HTTP/1.x only. No TLS and no HTTP/2 on the proxy port. For TLS, use a
  reverse proxy (see
  [Remote Access Through a Reverse Proxy](#remote-access-through-a-reverse-proxy)).
  Non-HTTP protocols still need `[[port_forwards]]`.
- The proxy is a foreground process. It does not auto-start; run it in a
  terminal, or wrap it in a
  [systemd user service](#run-as-a-systemd-user-service).
- The dashboard only exists while the proxy runs. Traffic history is in
  memory only and covers 10 minutes; it resets when the proxy restarts.
- Per-sandbox traffic is kept for at most 64 sandboxes; the least
  recently used one is evicted and loses its history. Per-route totals
  (`traffic.routes`) are unbounded.
- The sandbox list has no column sorting.
- A dashboard table re-renders every 2 s; text selection inside a table
  is lost on refresh.
- Daemon details need a sandbox that runs a current router; run
  `agent-circus up` once after updating agent-circus.
- Counts are per connection, and only the first request and response of
  a keep-alive connection are recorded.
- Direct `[[port_forwards]]` traffic does not pass the proxy and is not
  shown in the dashboard.
- Sandboxes created before this feature need one re-creation
  (`agent-circus rm -f && agent-circus up`) to get the router port.
- The router host port is picked at creation. If another process takes
  it later, `up` warns, and the sandbox needs a re-creation.
- The router needs `python3` in the guest image. The bundled image has
  it. Custom images without it get a warning and the proxy cannot reach
  their daemons.
- `*.localhost` resolution: Chrome, Firefox and curl resolve it to the
  loopback. Other clients may need an `/etc/hosts` entry.
- The `Host` header is not rewritten. Dev servers with strict host
  allow-lists may reject `*.localhost` names; Vite allows `.localhost`
  subdomains by default.
- Every local process can reach every exposed daemon through the proxy.
  This is the same exposure as loopback port forwards today. With
  `--public-url`, every client that passes the reverse proxy can
  reach them too (see
  [Remote Access Through a Reverse Proxy](#remote-access-through-a-reverse-proxy)).

## Host Entries

The hosts file of your host (`/etc/hosts` by default) maps names to IP
addresses. This is where a company VPN or a local test server adds its
names. The sandbox does not see these names, because it has its own hosts
file and its own resolver.

The `[hosts]` table forwards selected entries from the host hosts file
into the sandbox. The table uses the same pattern syntax as agent-circus:

``` toml
[hosts]
patterns = ["*.corp.internal", "myserver", "re:\\.vpn\\.example\\.com$"]
# file = "/etc/hosts"   # optional, defaults to /etc/hosts
```

A pattern matches a name in the hosts file. A pattern without `re:` is a
glob, where `*` matches any text. A pattern with `re:` is a regular
expression. Matching ignores upper and lower case. When one name of a
line matches, all names of that line are forwarded.

agent-circus writes the matching entries into a managed block in
`/etc/hosts` inside the sandbox. Everything outside this block stays as
it is. The block is refreshed at every `up`, `start`, and `exec`, so a
change on the host applies without re-creating the sandbox. Names resolve
through the guest resolver and never reach the DNS rules of msb.

Entries that point at a loopback address (`127.0.0.0/8` or `::1`) resolve
to the sandbox itself, not to your host. agent-circus warns about them.
Use `host.microsandbox.internal` (with the `host` network profile) to
reach services on your host instead.

Containers that an agent starts with the Docker engine inside the sandbox
do not get these entries.

If you remove the `[hosts]` table, the last block stays in the sandbox
until you re-create it. To empty the block without re-creating, set
`patterns = []` and run `agent-circus up` once.

## CA Certificates

Company networks often use a private certificate authority (CA). A TLS
inspection proxy or an internal server, such as an artifact store, uses
such a CA. Programs in the sandbox do not trust this CA by default, so
HTTPS requests to these servers fail.

Set `trust_host_cas = true` under `[msb.network]`:

``` toml
[msb.network]
trust_host_cas = true
```

agent-circus then creates the sandbox with `--trust-host-cas`. msb copies
every CA that the host trusts into the sandbox and adds it to the system
store of the sandbox.

The certificates must be in the CA store of the host. agent-circus does
not select or copy single certificates. The `[ca_certs]` table of
agent-circus is not supported; agent-circus logs a message and ignores it.
On Debian or Ubuntu hosts, put the certificate files into
`/usr/local/share/ca-certificates/` and run `sudo update-ca-certificates`
on the host.

Security note: every CA that the host trusts is also trusted in every
sandbox with this option. A CA that someone plants on the host is
trusted in the sandbox as well. The option is off by default.

The option applies only when the sandbox is created. After you change
it, or after you add or remove a CA on the host, re-create the sandbox:

``` shell
agent-circus rm -f && agent-circus up
```

agent-circus warns when the sandbox and the configuration disagree about
the option.

curl, git, the Docker engine, Node-based agents, Python (`requests`,
`ssl`) and uv use the system store. Codex is not verified yet. Changes
to the image need `agent-circus build` and a re-created sandbox.
Containers that an agent starts with the Docker engine inside the
sandbox do not get these certificates.
