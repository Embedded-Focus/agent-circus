# Integrations

## Plannotator sandbox setup

Plannotator shows plans in a review page in your host browser. The agent
session runs in the sandbox, so you forward the review server port to the
host. The review page has no login, so keep the host port on `127.0.0.1`.

Merge the following into `.agent-circus/config.toml`:

```toml
[env]
PLANNOTATOR_REMOTE = "1"
PLANNOTATOR_PORT = "19432"
PLANNOTATOR_URL_HOST = "127.0.0.1"
PLANNOTATOR_BROWSER = "none"
PLANNOTATOR_SHARE = "disabled"

[[port_forwards]]
guest_port = 19432
host_port = 19432
host = "127.0.0.1"
```

Start a sandbox with the port forward in place. If you added the port to an
existing sandbox, see [Port Forwarding](networking.md#port-forwarding).

```sh
agent-circus up
```

## Plannotator with Pi

Review Pi's plans in your host browser and send feedback to the same Pi
session. Use Pi in the sandbox for this example. If you limit
`[harnesses].enabled`, include `pi`.

Add the package to `.pi/settings.json` in your project.

```json
{
  "packages": ["npm:@plannotator/pi-extension@latest"]
}
```

Start the sandbox as shown in
[Plannotator sandbox setup](#plannotator-sandbox-setup), then run Pi:

```sh
agent-circus exec -- pi
```

Trust the project in Pi to load the extension. Run `/plannotator` in Pi and ask
it to draft a plan. When Pi submits the plan, open
<http://127.0.0.1:19432> in your host browser and send feedback.

## Plannotator with OpenCode

Review OpenCode's plans in your host browser and send feedback to the same
OpenCode session. Use OpenCode in the sandbox for this example. If you limit
`[harnesses].enabled`, include `opencode`.

agent-circus copies `~/.config/opencode/opencode.json` from your host into the
guest after every boot or start. Edit the file on the host, then start or
restart the sandbox. See [Agents and Editors](agents.md) for details.

Add the plugin to `opencode.json` in your project.

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugin": ["@plannotator/opencode@latest"]
}
```

The examples use `@latest` to follow new releases. Replace `@latest` with a
pinned version for a repeatable setup. The default `plan-agent` workflow
exposes the `submit_plan` tool to OpenCode's built-in `plan` agent only. To
use other planning agents, keep the options inside the same plugin entry:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugin": [
    ["@plannotator/opencode@latest", { "planningAgents": ["plan", "sisyphus"] }]
  ]
}
```

Start the sandbox as shown in
[Plannotator sandbox setup](#plannotator-sandbox-setup), then run OpenCode:

```sh
agent-circus exec -- opencode
```

Run the `plan` agent in OpenCode and ask it to draft a plan. When OpenCode
calls `submit_plan`, open <http://127.0.0.1:19432> in your host browser and
send feedback. Approval lets the agent continue. Feedback returns structured
annotations for a revision.

If the plugin cannot run its embedded server, it falls back to the
`plannotator` command. Install that command with the provision hook from
[Standalone Plannotator commands](#standalone-plannotator-commands). The slash
commands `/plannotator-review`, `/plannotator-annotate`, and
`/plannotator-last` need the command too.

### Standalone Plannotator commands

For commands such as `plannotator annotate`, add this provision hook. If you
already have a provision hook, add the install commands to it.

```toml
[hooks.provision]
timeout = 300
script = '''
set -euo pipefail

installer=$(mktemp)
trap 'rm -f -- "$installer"' EXIT

curl -fsSL https://plannotator.ai/install.sh -o "$installer"
# No --version flag: the installer fetches the latest release.
bash "$installer" --minimal --non-interactive

ln -sf "$HOME/.local/bin/plannotator" /usr/local/bin/plannotator
plannotator --version
'''
```

```sh
agent-circus up
printf '# Sample plan\n\n- Add a smoke test.\n' > plannotator-smoke.md
agent-circus exec -- plannotator annotate plannotator-smoke.md
```

Open <http://127.0.0.1:19432> while the command waits. Send feedback to see
it in your terminal.

## Plannotator with Vibe CLI (experimental)

Experimental: Plannotator does not support Vibe CLI officially. The setup
below worked in testing, but you must prompt the agent to interact with
Plannotator. No automatic plan-review gate exists on current Vibe.

Vibe 3.0.0 removed the `plan` agent and the `exit_plan_mode` tool. An
automatic variant of this integration exists: a `pre_tool` hook on
`exit_plan_mode` in `~/.vibe/hooks.toml`. It needs that tool, so it works
only on Vibe 2.25 to 2.x. The built-in `mistral-vibe` harness installs a
Vibe 3.x release, so use the manual flow below. If you limit
`[harnesses].enabled`, include `mistral-vibe`. Sign in as described in
[Signing in to Mistral Vibe](agents.md#signing-in-to-mistral-vibe).

Install the `plannotator` command in the guest with the provision hook from
[Standalone Plannotator commands](#standalone-plannotator-commands). That
hook symlinks the binary to `/usr/local/bin/plannotator`. Start the sandbox
as shown in [Plannotator sandbox setup](#plannotator-sandbox-setup), then run
Vibe:

```sh
agent-circus up
agent-circus exec -- vibe
```

Prompt the agent to interact with Plannotator, for example: "Review the plan
in `plan.md` with Plannotator." The agent runs the `plannotator` command in
the sandbox, and the review server waits on the forwarded port. Open
<http://127.0.0.1:19432> in your host browser and send your feedback there.
The feedback returns to the agent's terminal, and the agent reads it and
revises the plan.
