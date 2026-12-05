# Git and SSH

This page describes git worktrees, the git configuration, and SSH agent forwarding in the sandbox.

## Git Worktrees

agent-circus supports Git worktrees through the worktree mirror. It is on
by default (`[git] worktree_mirror = true`). To turn it off, set:

``` toml
[git]
worktree_mirror = false
```

A `[git]` table also turns on the forwarding of your host Git
configuration (see "Git Configuration"), even when it only sets
`worktree_mirror`.

The mirror adds a second bind mount for the workspace at its exact host absolute
path inside the sandbox (in addition to the standard `/workspace` mount).
Both paths point to the same directory, so Git's recorded absolute paths
are valid on both sides of the sandbox boundary — `git worktree list`,
`git worktree add`, and all other operations that consume or emit absolute
paths work without any manual path rewriting.

The mount applies at sandbox creation, like all msb mounts. agent-circus
warns when an existing sandbox was created without the mirror. Remove and
re-create the sandbox to apply the flag:

``` shell
agent-circus rm -f && agent-circus up
```

Earlier releases had the mirror off by default. A sandbox created by such
a release has no mirror mount, so agent-circus warns until you re-create
it, or until you set `worktree_mirror = false` to keep the old behavior.
Re-creating removes the guest state: installed packages and the result of
the `provision` hook (Docker data survives only with
`docker_disk_persist`).

When agent-circus cannot add the default mirror, because the host path of
the workspace is already a mount target in the sandbox (for example a
workspace at `/workspace` on the host, as in a dev container), it boots
without the mirror and logs a short note. An explicit
`worktree_mirror = true` stops with an error in that case instead.

With the mirror on, agents start in the host path of the workspace
instead of `/workspace` (unless `[agent] workdir` or `exec --workdir`
sets another directory). Git then records paths that are valid on the
host, and you do not need extra instructions in `AGENTS.md`. ACP sessions
from an editor still open in `/workspace`, because the editor maps file
paths to it; the git wrapper runs their worktree commands through the
host path (see below).

Create worktrees below `.agent-circus/worktrees/`, for example
`git worktree add .agent-circus/worktrees/my-branch -b my-branch`.
agent-circus creates this directory on `up`, `start`, and `exec` in the main
checkout, with a `.gitignore` that hides it from `git status`. It is part
of the workspace mount, so the worktree and its uncommitted files are
visible on the host, and Git paths are valid on both sides. Claude Code's
own worktrees in `.claude/worktrees/` work the same way. Add
`.claude/worktrees/` to your `.gitignore` if you use them.

A worktree outside the workspace (such as `../my-branch`) created in the
sandbox exists only in the sandbox. agent-circus warns about such worktrees
on `up`, `start`, `exec`, and `destroy`. They are lost when you remove the
sandbox and leave a stale entry in `.git/worktrees/` (clean it up with
`git worktree prune`). Without `worktree_mirror`, worktrees in
`.agent-circus/worktrees/` record `/workspace` paths that are invalid on
the host; agent-circus warns about this as well.

The sandbox runs `git` through a small wrapper (`/usr/local/bin/git`,
installed by agent-circus on every start). It rejects `git worktree add`
and `git worktree move` to paths outside `.agent-circus/worktrees/` and
`.claude/worktrees/`. Agents act on the first lines of an error, so the
error starts with the command to run: the rejected command, rewritten to
run in the repository root with a target below `.agent-circus/worktrees/`
(named after the new branch or the rejected path). Then follow one line
with the reason (for example "outside the workspace", so the worktree
would be lost with the sandbox) and a warning not to bypass the check
with `/usr/bin/git`:

``` text
fatal: agent-circus: rejected worktree path /home/user/feature
Run this instead:
  git -C /home/user/myrepo worktree add .agent-circus/worktrees/feature -b feature
Why: /home/user/feature is outside the workspace. A worktree there would exist only in this sandbox and would be lost when the sandbox is removed.
Do not use /usr/bin/git to get around this check: the worktree would not work correctly on the host.
```

All other Git commands pass through
unchanged. The wrapper guides agents; it is not a security boundary:
`/usr/bin/git` bypasses it. Worktrees that Codex creates under `~/.codex`
are rejected as well, because their paths differ between host and
sandbox.

With `worktree_mirror = true`, `/workspace` and the host path are the
same directory, but Git records the path it is given. Agents in ACP
sessions work in `/workspace`, so the wrapper translates their worktree
commands: `git worktree add`, `move`, `remove`, `lock`, `unlock` and
`repair` on this checkout through `/workspace` run through the host path
instead, with every path argument mapped to it. For example,
`git worktree add .agent-circus/worktrees/feature -b feature` in
`/workspace` runs as
`git -C /home/user/myrepo worktree add /home/user/myrepo/.agent-circus/worktrees/feature -b feature`.
The wrapper prints one line that says so. The new worktree is also
reachable as `/workspace/.agent-circus/worktrees/feature`, and Git works
there as well. A target outside the worktree directories is still
rejected, with a suggestion through the host path, e.g.
`git worktree add ../feature -b feature` becomes
`git -C /home/user/myrepo worktree add .agent-circus/worktrees/feature -b feature`.
With `--git-dir` or `--work-tree`, the wrapper does not translate and
rejects every target through `/workspace`.

An agent can still create a worktree through `/workspace` without the
wrapper, for example with `/usr/bin/git` or with a Git library inside a
harness. Git then records `/workspace` paths, and the worktree is broken
on the host although its files are there. With `worktree_mirror = true`,
agent-circus repairs such worktrees on the host at every `up`, `start` and
`exec`: for each registered worktree below `/workspace` whose directory
exists in the workspace, it runs `git worktree repair` with the host
path, and logs `Repaired Git worktree ...`. This needs `git` on the
host; without it, agent-circus prints a warning. Until the next `up`,
`start` or `exec`, the worktree stays broken on the host. Without the
mirror, agent-circus does not repair anything, because `/workspace` paths
are the only paths that work in the sandbox then.

agent-circus does not run in a linked worktree (a directory created with
`git worktree add`). Its Git metadata lives in the main repository, outside
the sandbox, so Git cannot work inside the sandbox. `up`, `start`, and
`exec` fail with an error when the workspace or one of its parent
directories is a linked worktree. Run agent-circus from the main checkout and
create or change worktrees there, on the host or in the sandbox. `ps`,
`stop`, `rm`, and `destroy` still work, so you can remove a sandbox that
was created in a worktree earlier.

The remaining agent-circus `[git]` keys are supported as well; see
"Git Configuration".

## Git Configuration

The `[git]` table forwards the git configuration of your host into the
sandbox. Agents in the sandbox then use your git identity, and they can
sign commits with your SSH key. Any `[git]` table turns forwarding on,
even when it only sets `worktree_mirror`:

``` toml
[git]
config_path = "~/.gitconfig"                # optional, default search
signing_key_path = "~/.ssh/id_ed25519.pub"  # optional, SSH public key
worktree_mirror = true                      # optional; see "Git Worktrees"
```

With no `config_path`, agent-circus uses the first file that exists:
`~/.gitconfig`, then `$XDG_CONFIG_HOME/git/config` (default
`~/.config/git/config`). Only the first file is copied.

agent-circus writes three files into the sandbox, below
`/root/.config/agent-circus/git/`: the copy of the host gitconfig, the
copy of the signing key, and a managed gitconfig that includes the host
copy and sets `user.signingkey`. Symlinks on the host (for example from
home-manager) are followed; the sandbox gets a copy of the target file. The top of `/root/.gitconfig` in the
sandbox gets one managed include block that points at the managed
file. Everything else in `/root/.gitconfig` stays as it is. Your own
`git config --global` changes in the sandbox stay and win over host
settings, because git uses the last value it reads.

The files are refreshed at every `up`, `start`, and `exec`. The copy is
one-way: guest-side edits of the copies are overwritten. If you remove
the `[git]` table, the last files stay in the sandbox until you
re-create it.

To sign commits in the sandbox, set `gpg.format = ssh` in the host git
config, point `signing_key_path` at your **public** key, and configure
the `[ssh]` table so the SSH agent is forwarded. git then signs with
`ssh-keygen` and the private key stays in your host agent. agent-circus
refuses files that do not look like one OpenSSH public key, and it never
copies a file that contains a private key.

Missing or invalid files never stop a command. agent-circus logs a warning
(or an INFO message when no default gitconfig exists) and forwards the
parts it can.

Limitations:

- Host paths inside the host gitconfig do not exist in the sandbox.
  This affects `includeIf` targets, `core.excludesFile`,
  `gpg.ssh.allowedSignersFile`, and credential helpers. Signing works,
  but `git log --show-signature` may not verify signatures.
- The host gitconfig may contain secrets, for example tokens in remote
  URLs. They are copied into the sandbox.

## SSH Agent Forwarding

An SSH agent is a small program on your host that holds your private SSH
keys and signs requests for them. With agent forwarding, the `ssh` and
`git` commands inside the sandbox use this agent. Git over SSH then works
without a private key in the sandbox, and no private key material ever
enters the guest.

Add an `[ssh]` table to `.agent-circus/config.toml` to turn the forwarding
on. An empty table is enough:

``` toml
[ssh]
```

The host needs a running SSH agent. Make sure that `SSH_AUTH_SOCK` is set
and that `ssh-add -l` on the host lists your keys. When `SSH_AUTH_SOCK` is
not set, `up` and `start` fail with an error before msb runs.

You can copy an SSH client configuration and a `known_hosts` file into the
sandbox:

``` toml
[ssh]
config_path = "~/.ssh/config"
known_hosts_path = "~/.ssh/known_hosts"
```

agent-circus copies these files to `/root/.ssh` after every `up` and
`start`. The copy is one-way. Files that you edit inside the sandbox are
overwritten at the next refresh. Symlinks on the host (for example from
home-manager) are followed; the sandbox gets a copy of the target file.

A host `~/.ssh/config` with macOS-only options such as `UseKeychain`
makes `ssh` inside the sandbox fail. Add this line at the top of the file:

``` ssh-config
IgnoreUnknown UseKeychain
```

`IdentityFile` entries that point at host paths produce warnings only.
The keys come from the agent, not from files in the sandbox.

Two setup steps apply:

1. Rebuild the image once with `agent-circus build`. The image then contains
   `openssh-client` and `socat`.
2. Re-create the sandbox when you add or remove the `[ssh]` table:
   `agent-circus rm -f && agent-circus up`. The connection route between the
   sandbox and the host agent is fixed at sandbox creation.

After every boot and start, agent-circus refreshes the route target and runs
`ssh-add -l` inside the sandbox. The check warns when it cannot reach the
agent, for example after you restarted the agent on the host. Run
`agent-circus up` again in that case, so agent-circus refreshes the route.

Warning: every process in the sandbox can ask the host agent to sign. Run
`ssh-add -c` on the host to confirm each use, or run a dedicated agent
with only the keys that the sandbox needs.
