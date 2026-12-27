# Agents and Editors

This page describes how you run agents in the sandbox, how you connect an editor, and how you record execution traces.

## Running Agents

Boot the sandbox once, then start a harness:

``` shell
agent-circus up
agent-circus exec
```

Without a command, `exec` starts Pi, the default harness. To run another
command, pass it after `--`:

``` shell
agent-circus exec -- bash
agent-circus exec -- docker ps
agent-circus exec -- opencode
agent-circus exec -- claude
agent-circus exec -- codex
```

`exec` boots the sandbox first when it is not running. The workspace is
mounted at the same absolute path as on the host, so file paths agree
between your editor and the agent.

agent-circus installs the harnesses from definitions. The built-in
harnesses and their versions are described in
[Harnesses](harnesses.md#the-built-in-harnesses). The five default
harnesses bring:

- [Pi](https://pi.dev/) (Earendil Works), the default interactive harness,
  with the `pi-acp` ACP adapter
- [OpenCode](https://opencode.ai/) (SST), which has ACP support built in
- [Claude Code](https://github.com/anthropics/claude-code) (Anthropic),
  with the `claude-agent-acp` ACP adapter
- [Codex](https://github.com/openai/codex) (OpenAI), with the `codex-acp`
  ACP adapter
- [Mistral Vibe](https://github.com/mistralai/mistral-vibe) (Mistral AI),
  which has ACP support built in

Hermes Agent is built-in but not a default. See
[Hermes Agent](#hermes-agent) to enable it.

Editors and IDEs connect to the agents through the
[Agent Client Protocol](https://agentclientprotocol.com/) (ACP). In ACP mode,
the editor talks to the agent through the sandbox, and the sandbox boundary
stays in place. See [ACP Sessions](#acp-sessions) and
[Setting up Editors to Work with ACP](#setting-up-editors-to-work-with-acp).

agent-circus brings your host harness configuration into the sandbox:

- **Claude Code and Codex**: the host config directories `~/.claude` and
  `~/.codex` are bind-mounted into the guest (`/root/.claude` and
  `/root/.codex`) when the sandbox is created. The mount is read-write and
  carries the credentials file (`.credentials.json`, `auth.json`), so a
  login or token refresh inside the sandbox persists on the host, and the
  other way around. A missing host directory is skipped with a warning;
  create it and re-create the sandbox (`agent-circus rm -f && agent-circus up`)
  to mount it. Because msb fixes mounts at creation, agent-circus also warns
  when a running sandbox was created without a mount that is expected now.
- **Pi and OpenCode**: selected config files (`~/.pi/agent/settings.json`,
  `~/.pi/agent/models.json`, `~/.config/opencode/opencode.json`) are copied
  into the guest after every boot or start. The copy is one-way: guest-side
  edits to these files are overwritten by the next refresh. Authenticate
  through `env_passthrough` (see [Secrets](configuration.md#secrets)).
- **Mistral Vibe**: the sandbox mounts the host's `~/.vibe` at
  `/root/.vibe` with read and write access. See
  [Signing in to Mistral Vibe](#signing-in-to-mistral-vibe).

agent-circus pre-trusts the agent workdir (`[agent] workdir`), the
worktree mirror path (when enabled), and every
`additional_dirs` mount for pi and pi-acp: after each boot or start it
writes `~/.pi/agent/trust.json` in the guest, so the first harness start in
a new sandbox does not ask to trust the directory. The write is idempotent
and **overwrites** an existing trust file — add your own entries through
the configuration, not by editing the file in the guest. If the write
fails, agent-circus warns and pi simply asks on first start, as before.

### Signing in to Mistral Vibe

Create `~/.vibe` on your host before creating the first sandbox. If a
sandbox already exists without the mount, recreate it to pick up the
directory. With the built-in `mistral-vibe` harness enabled, run:

```sh
agent-circus exec --env VIBE_TOKEN_STORE=file -- vibe --setup
```

Follow the setup prompts. If Vibe shows a device code, open the sign-in
page in your host browser. The file store saves your account login in
the mounted directory, so other project sandboxes on the same host can
reuse it and write token updates back.

The mount shares files in `~/.vibe`. If your existing login is in your
host's OS keyring, sign in again inside the sandbox. If you use an API
key, you can export `MISTRAL_API_KEY` on the host and add
`"re:^MISTRAL_API_KEY$"` to your existing top-level `env_passthrough`
list. The pattern skips the variable when it is unset. See
[Secrets](configuration.md#secrets).

### Hermes Agent

[Hermes Agent](https://github.com/NousResearch/hermes-agent) is a
built-in harness that is not a default. Enable it with the five default
harnesses in the project configuration. Hermes needs an
OpenAI-compatible model server, a model name, and a Webapp password.
The `HERMES_MODEL_API_KEY` host variable is optional.

``` toml
# .agent-circus/config.toml
[harnesses]
enabled = ["pi", "opencode", "claude-code", "codex", "mistral-vibe", "hermes"]

[harnesses.hermes.settings]
model_base_url = "http://host:8000/v1"
model = "my-model"
```

Set `HERMES_WEBAPP_PASSWORD` in every shell that starts the sandbox.
Set `HERMES_MODEL_API_KEY` too when the model server needs a key:

``` shell
export HERMES_WEBAPP_PASSWORD='...'
export HERMES_MODEL_API_KEY='...'
```

`HERMES_WEBAPP_PASSWORD` is the password of the Webapp user `admin`.
agent-circus stops the start when `HERMES_WEBAPP_PASSWORD` is missing.
`model_base_url` and `model` are also required.

Boot the sandbox and start the Hermes CLI:

``` shell
agent-circus up
agent-circus exec -- hermes
```

The Webapp runs as the `hermes` daemon on guest port 9120. Read the
Webapp address in the first terminal:

``` shell
agent-circus urls
```

Start the central proxy in a second terminal and keep it running. See
[Using the proxy](networking.md#using-the-proxy):

``` shell
agent-circus proxy
```

Open the URL in the `URL` column for `hermes`. Sign in as user `admin`
with the password in `HERMES_WEBAPP_PASSWORD`.

#### Home and Backups

The Hermes home is the data store `hermes-home` at `/var/lib/hermes`
with a default size of 10G. Hermes keeps memories, skills, sessions,
and its configuration there. `agent-circus rm` keeps the store.
`agent-circus rm --data` deletes it. See
[Back Up and Restore a Store](configuration.md#back-up-and-restore-a-store)
and [Move to a Larger Store](configuration.md#move-to-a-larger-store).
Make a backup before you move to a new Hermes version.

The startup hook removes the folder `installs/` in the home when a new
harness version changes the Python packages. Hermes installs optional
packages again when it needs them.

#### Model Settings

The startup hook writes the model settings at the first start. It writes
them again after a changed `model`, a changed `model_base_url`, or a
first `HERMES_MODEL_API_KEY`. A model that you select in Hermes stays
until then. A removed `HERMES_MODEL_API_KEY` does not delete the stored
key.

#### Messaging and Scheduled Jobs

Hermes can answer in Telegram, Discord, and Slack. No platform starts
before you add its token.

1. Run `agent-circus exec -- hermes gateway setup` and follow the setup
   prompts. See the
   [Hermes messaging guide](https://hermesagent.com/docs/user-guide/messaging)
   for the platforms.
2. Run `agent-circus daemon restart hermes`.
3. Write to the bot. The bot returns a code.
4. Run `agent-circus exec -- hermes pairing approve telegram <code>` to
   admit the user.

Hermes stores the tokens in the data store `hermes-home`. The tokens
survive `rm -f`, and each backup of the store contains them.

By default, Hermes rejects unknown users. Warning: every person whom you
admit can make the agent run commands in the sandbox and change the files
of the project. Do not set `GATEWAY_ALLOW_ALL_USERS=true`.

Each project needs its own bot. Telegram rejects two gateways with the same
token.

The bot answers and the scheduled jobs run only while the sandbox runs.
Run `agent-circus exec -- hermes cron list` to see the scheduled jobs. Run
`agent-circus exec -- hermes cron status` to see if the scheduler runs.

Platforms that connect out, such as Email, Mattermost, and Matrix, are not
tested. Platforms that need a public address (Teams, LINE, SMS, WhatsApp
Cloud) or another program (Signal, WhatsApp) are not supported.

#### Tailscale Access

For access from a browser on the tailnet, replace the harness daemon
with a project `[[daemons]]` entry. The project entry must contain the
complete command. The gateway must listen on `0.0.0.0:9120` so that the
port forward can reach it. Add a `[[port_forwards]]` entry and set
`public_url` to the Tailscale address. This command prints the address
on the host. It needs `jq`:

``` shell
echo "https://$(tailscale status --json | jq -r '.Self.DNSName' | sed 's/\.$//'):8443"
```

The complete configuration:

``` toml
# .agent-circus/config.toml
[harnesses]
enabled = ["pi", "opencode", "claude-code", "codex", "mistral-vibe", "hermes"]

[harnesses.hermes.settings]
model_base_url = "http://host:8000/v1"
model = "my-model"
public_url = "https://host.tailnet.ts.net:8443"

[[daemons]]
name = "hermes"
command = ["hermes", "gateway", "run", "--no-supervise", "--listen", "0.0.0.0:9120"]
port = 9120

[[port_forwards]]
container_port = 9120
host_port = 9120
host = "127.0.0.1"
```

Run `agent-circus rm -f && agent-circus up` after the configuration
change. A port forward applies at sandbox creation only. The data store
`hermes-home` stays across `rm -f`.

Publish the forwarded port with Tailscale:

``` shell
tailscale serve --bg --https=8443 http://127.0.0.1:9120
```

Open `https://host.tailnet.ts.net:8443/` and sign in as user `admin`.
The address in `public_url` must match the browser address. The Webapp
accepts chat connections from one address only.

All users share the one `admin` account and a shell in the sandbox.

Do not use `tailscale funnel` for this port. It publishes the Webapp on
the internet. Do not set `host = "0.0.0.0"` in the `[[port_forwards]]`
entry. That opens port 9120 for the whole local network without
encryption.

#### Limits

The harness has these limits:

- No ACP.
- No browser tools.
- No voice features. The install removes ffmpeg.
- One address for the Webapp. It accepts chat connections from this
  address only.

The first install takes some minutes and adds about 1 GB to the image.

Do not run `hermes gateway install`, `hermes webapp`, or `hermes update`
in the sandbox:

- `hermes gateway install`: agent-circus already starts the gateway as
  the `hermes` daemon.
- `hermes webapp`: agent-circus already serves the Webapp through the
  `hermes` daemon.
- `hermes update`: it changes the sealed installation below
  `/opt/harnesses/hermes`. To change the Hermes version, set `hermes` in
  `[harnesses.hermes.versions]` and re-create the sandbox.

### Skills

Project skills need no setup: they live in the repository
(`.agents/skills/`, `.claude/skills/`, `.pi/skills/`), and the workspace
is mounted read-write. Install them on the host or from inside the
sandbox. Use relative symlinks; installers such as `npx skills` already
do this. Absolute symlinks to host paths break inside the sandbox;
`up` and `start` warn about skill links that do not resolve there.

- User skills in `~/.pi/agent/skills`,
  `~/.config/opencode/skills` and `~/.config/opencode/skill` are mounted
  read-only at the same paths below `/root`. A skill changed in the
  sandbox would later run on your host, so the mount refuses writes.
- Install user skills on the host. A new skill appears in a running
  sandbox; restart the agent session to load it. If the directory did
  not exist when the sandbox was created, re-create the sandbox with
  `agent-circus rm -f && agent-circus up`. `up` warns when a user skill
  directory exists on the host but is not mounted in the sandbox.
- `~/.claude/skills` and `~/.codex/skills` are part of the read-write
  config mounts, so they are not read-only.
- Skills that an agent writes in the sandbox land in the project.
  Review them, then move them to your user directory on the host if you
  want them everywhere.

#### System skills

System skills are skills that every sandbox sees. They live in a store
on the host, by default `~/.local/share/agent-circus/system-skills/`
(below `$XDG_DATA_HOME` when that is set). Set `[skills] store` to
use another absolute path (`~` is allowed). agent-circus reads this key
only from the user config (`~/.config/agent-circus/config.toml`); it
ignores it in a project config, with a warning, because the store is
the same for all projects.

Manage the store with:

``` shell
agent-circus skills add <owner>/<repo> --skill <name> -y
agent-circus skills list
agent-circus skills remove <name> -y
agent-circus skills update
agent-circus skills check
agent-circus skills find <query>
```

Each command runs the `skills` CLI inside a short-lived sandbox that
mounts the store read-write, so the host needs no Node.js. You do not
type `-g`; agent-circus adds it for you. Every command boots a VM and
can take up to a minute. The installer uses the configured network
profile and needs access to npm and the git host. Private repositories
do not work: the installer has no SSH agent and no git credentials.
dockerd inside the installer has no disk and fails; that is harmless.
A running agent may briefly see a half-copied skill during an install.

Agents see the skills at `/root/.agents/skills`, read-only. msb enforces
this on the host side, so agents cannot change them. A new skill shows
up in a running sandbox; restart the agent session to load it.
Sandboxes created before this feature need one
`agent-circus rm -f && agent-circus up`.

Codex, Pi and OpenCode read the skills at `/root/.agents/skills`. Claude
Code (also through `claude-agent-acp`) reads them as managed skills at
`/etc/claude-code/.claude/skills`, the same store folder mounted a
second time. If a new skill does not show up in a running Claude Code
session, restart the session. A system skill wins over a skill with the
same name in `~/.claude/skills`. Claude Code ignores this folder when
your account gets managed settings from a Claude organization, or when
`CLAUDE_CODE_DISABLE_POLICY_SKILLS` is set. Sandboxes created before
Claude Code support also need one `agent-circus rm -f && agent-circus up`.

Your host `~/.agents/skills` directory is **not** used. agent-circus is
independent of it; with `--log-level DEBUG`, `up` notes when that
directory holds skills. To
move skills from there, install them again with
`agent-circus skills add`.

### ACP Sessions

For an ACP session from an editor or IDE, add `--acp`:

``` shell
agent-circus exec --acp -- pi-acp
agent-circus exec --acp -- opencode acp
agent-circus exec --acp -- claude-agent-acp
agent-circus exec --acp -- codex-acp
agent-circus exec --acp -- maki acp
```

Maki is not a default harness. Before you use the last command, add
`maki` to `[harnesses] enabled` and configure a model provider for Maki.

In ACP mode, agent-circus streams the session between your editor and the
sandbox without a pseudo-terminal. Standard output carries only ACP
messages. agent-circus keeps standard error silent: editors treat any
stderr output from the agent as an API error and show an error dialog
for it. Warnings and status messages therefore go to the log file (see
[Configuration](configuration.md#configuration) below); pass `--log-file` or configure
`[logging]` to keep them, otherwise `/tmp/agent-circus-acp.log` is used. Fatal errors
still print to standard error right before agent-circus exits. The stream
copies bytes without change, so large messages and non-ASCII text
arrive intact. When the editor disconnects, agent-circus stops the agent
process in the sandbox.

## Setting up Editors to Work with ACP

### Emacs

This is a working [agent-shell](https://github.com/xenodium/agent-shell)
configuration based on agent-circus. The runner starts the harness through
`agent-circus exec --acp`, so the editor talks to the sandbox over ACP. The
path resolver maps file paths between your editor and the `/workspace`
mount in the sandbox. The same code is available as a package in
[`emacs/agent-shell-circus.el`](../emacs/agent-shell-circus.el); put it on
your `load-path` and add `(require 'agent-shell-circus)` to your init file.

By default, the sandbox carries Pi, OpenCode, Claude Code, Codex, and
Mistral Vibe. agent-shell knows the harness command for every agent it
supports (for example `'("opencode" "acp")` for OpenCode); these defaults
name the harnesses that ship in the sandbox image, so the runner returns
the exec prefix only. API keys do not go into this configuration; agent-circus reads them
from `env_passthrough` on the host. The workspace guest path is fixed at
`/workspace` and cannot be remounted elsewhere.
The runner writes the agent-circus log to `/tmp/agent-circus.log`; see
[Configuration](configuration.md#configuration) for logging in ACP mode.

For Mistral Vibe, [sign in once](#signing-in-to-mistral-vibe) and follow
the optional authentication setup in the sample file. Then run
`M-x agent-shell-mistral-start-vibe` to launch `vibe-acp` in the sandbox
with your saved login.

agent-shell has no built-in support for Maki, so the sample adds it to the
agent list. Add `maki` to `[harnesses] enabled` and re-create the sandbox.
Then run `M-x agent-shell-circus-start-maki`, or select Maki in the agent
list of `M-x agent-shell`.

``` emacs-lisp
(defvar rpo/agent-shell-circus-workspace-path "/workspace/"
  "Workspace path inside the agent-circus sandbox, with a trailing slash.")

(defun rpo/agent-shell-circus-resolve-path (path)
  "Resolve PATH between local filesystem and the sandbox workspace.

For example:

- /workspace/README.md
    => /home/you/projects/my-project/README.md
- /home/you/projects/my-project/README.md
    => /workspace/README.md"
  (let* ((cwd (file-name-as-directory (expand-file-name (agent-shell-cwd))))
         (guest-path rpo/agent-shell-circus-workspace-path)
         ;; The agent chooses PATH. Collapse ".." before the prefix tests,
         ;; or a path such as CWD/../../.bashrc leaves the project.
         (path (expand-file-name path)))
    (cond
     ;; Local -> sandbox
     ((string= (file-name-as-directory path) cwd)
      guest-path)
     ((string-prefix-p cwd path)
      (concat guest-path (string-remove-prefix cwd path)))
     ;; Sandbox -> local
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

(defun rpo/agent-shell-circus-runner (_buffer)
  "Return the agent-circus exec command prefix for any agent.

The prefix is the same for every agent-shell buffer, so the buffer
argument is unused.

This returns the prefix only. agent-shell appends the agent's own
ACP command (for example \\='(\"opencode\" \"acp\") for OpenCode)
after the prefix. Do NOT add a harness command to the prefix: the
doubled command makes the guest harness reject its arguments."
  (list "agent-circus" "--log-level" "DEBUG"
        "--log-file" "/tmp/agent-circus.log"
        "exec" "--acp" "--"))

(defun agent-shell-circus-make-maki-config ()
  "Return the agent-shell configuration for Maki.

agent-shell has no built-in support for Maki. The `maki' harness must
be enabled in the agent-circus configuration."
  (agent-shell-make-agent-config
   :identifier 'maki
   :mode-line-name "Maki"
   :buffer-name "Maki"
   :shell-prompt "Maki> "
   :shell-prompt-regexp "Maki> "
   :welcome-function #'agent-shell-welcome-message
   :client-maker (lambda (buffer)
                   (agent-shell--make-acp-client
                    :command "maki"
                    :command-params '("acp")
                    :context-buffer buffer))
   :install-instructions "Enable `maki' in the agent-circus configuration."))

(defun agent-shell-circus-start-maki ()
  "Start a new Maki session in the project sandbox."
  (interactive)
  (agent-shell--dwim :config (agent-shell-circus-make-maki-config)
                     :new-shell t))

(use-package agent-shell
  :ensure t
  :config
  (setq acp-logging-enabled t)
  (setq agent-shell-command-prefix #'rpo/agent-shell-circus-runner)
  (setq agent-shell-path-resolver-function #'rpo/agent-shell-circus-resolve-path)
  (setq agent-shell-file-completion-enabled t)
  (add-to-list 'agent-shell-agent-configs
               #'agent-shell-circus-make-maki-config t))
```

Start the sandbox before the first session, or keep it running. `exec`
boots the sandbox by itself, but the first session then waits for the boot.

``` shell
agent-circus up
```

## Execution Traces

An execution trace records resource use and ACP traffic metadata for one
agent session. The trace does not change the ACP byte stream. For terminal
sessions, it also does not intercept the terminal input or output.

Use `--trace` to enable a trace for one session:

``` shell
agent-circus exec --trace -- pi
agent-circus exec --trace --acp -- pi-acp
```

By default, agent-circus writes each trace to a new directory under
`.agent-circus/traces/`. The `latest` file contains the ID of the newest
trace. The project `.gitignore` excludes the `.agent-circus` directory.
agent-circus does not delete old traces. Remove old trace directories when you
no longer need them.

Use this configuration to enable traces for all `exec` commands:

``` toml
[tracing]
enabled = true
directory = ".agent-circus/traces"
sample_interval = 1.0
repetition_threshold = 64
capture_payloads = false
max_payload_bytes = 104857600
```

The `sample_interval` value sets the time in seconds between resource
samples. The `repetition_threshold` value sets the number of equal bytes that
creates an event. Relative values for `directory` use the project workspace
as their base.

Command-line options take priority over the configuration:

``` shell
agent-circus exec --trace --trace-sample-interval 0.5 -- pi
agent-circus exec --no-trace -- pi
agent-circus exec --trace --trace-dir /tmp/msb-traces -- pi
```

### Trace Files

Each trace directory contains files for one execution. The trace directory
uses mode `0700`. Trace files use mode `0600` because some files can contain
project or session data.

The main files are:

| File | Contents |
| --- | --- |
| `manifest.json` | Trace version, start time, sandbox resources, executable name, and environment variable names. |
| `summary.json` | Exit status, duration, maximum VM use, stream counts, and repetition event count. |
| `events.jsonl` | Trace lifecycle events, collector errors, and repeated-byte events. |
| `vm-metrics.jsonl` | VM CPU, memory, disk, and network samples from `msb metrics`. |
| `processes.jsonl` | Guest process CPU, memory, I/O, thread, and file descriptor samples from `/proc`. |
| `acp-transport.jsonl` | ACP chunk direction, size, hash, newline count, and longest equal-byte run. |
| `msb-system.jsonl` | Microsandbox lifecycle, runtime, and kernel log entries. |
| `agent-circus.log` | Log messages from agent-circus during the execution. |
| `collector-errors.log` | Error output from trace collector processes. |

The process trace does not save command arguments or environment values. The
manifest saves only the executable name. These limits prevent common prompts
and API keys from entering the normal trace files.

`acp-transport.jsonl` contains data only for ACP sessions. A terminal trace
still contains VM metrics and guest process samples. Microsandbox records only
the first primary exec session in its execution log, so this trace does not
use that log as a copy of the agent stream.

### Raw ACP Payloads

Use `--trace-payloads` when chunk metadata is not sufficient. This option also
enables tracing. It saves the exact ACP input, output, and error streams under
the `payloads/` directory.

``` shell
agent-circus exec --acp --trace-payloads -- pi-acp
```

Raw payloads can contain prompts, source code, tool results, and credentials.
Do not share these files without inspection. The `max_payload_bytes` value
limits each stream, and metadata collection continues after this limit.

### Evaluate a Trace

Read `summary.json` first. It shows whether the agent exited normally and
whether the repetition detector found an incident. It also shows the maximum
VM CPU and memory values that were available.

``` shell
trace_id=$(cat .agent-circus/traces/latest)
trace_dir=".agent-circus/traces/$trace_id"
jq . "$trace_dir/summary.json"
```

Read all repeated-byte events with this command:

``` shell
jq 'select(.event == "repetition_detected")' "$trace_dir/events.jsonl"
```

Byte `33` is the ASCII value for `!`. If an event contains byte `33`, use its
time and sequence values to find the related ACP chunk:

``` shell
jq 'select(.longest_repeated_byte.count >= 64)' \
  "$trace_dir/acp-transport.jsonl"
```

Use the VM metrics to compare CPU and memory at the incident time:

``` shell
jq '{timestamp, cpu_percent, memory_bytes, memory_limit_bytes, net_rx_bytes, net_tx_bytes}' \
  "$trace_dir/vm-metrics.jsonl"
```

Use the process samples to find the processes that gained the most CPU ticks
during the trace. One CPU tick is a kernel accounting unit. The sample file
records the kernel tick rate. The process tick values are cumulative.

``` shell
jq -s '
  [.[].processes[]]
  | group_by(.pid)
  | map(
      select(length > 1)
      | {
          pid: .[0].pid,
          name: .[0].name,
          cpu_ticks: (
            (.[-1].user_ticks + .[-1].system_ticks)
            - (.[0].user_ticks + .[0].system_ticks)
          ),
          max_resident_pages: (map(.resident_pages) | max)
        }
    )
  | sort_by(.cpu_ticks)
  | reverse
  | .[:10]
' "$trace_dir/processes.jsonl"
```

If raw payload capture was enabled, search the agent output for a long run of
exclamation marks:

``` shell
rg -a -n '!{64}' "$trace_dir/payloads/agent-to-client.bin"
```

If the raw ACP output contains the run, the agent harness sent it to the ACP
client. If the VM CPU also rises, use `processes.jsonl` to identify the busy
guest process. If only VM CPU rises, inspect `msb-system.jsonl` and
`collector-errors.log` for a runtime or collector failure.
