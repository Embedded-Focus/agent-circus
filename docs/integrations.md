# Integrations

## Plannotator with Pi

Review Pi's plans in your host browser and send feedback to the same Pi session.
Use Pi in the sandbox for this example. If you limit `[harnesses].enabled`,
include `pi`.

Add the package to `.pi/settings.json` in your project.

```json
{
  "packages": ["npm:@plannotator/pi-extension@0.29.47"]
}
```

Merge the following into `.agent-circus/config.toml`. Keep the host port on
`127.0.0.1` because the review page has no login.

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
agent-circus exec -- pi
```

Trust the project in Pi to load the extension. Run `/plannotator` in Pi and ask
it to draft a plan. When Pi submits the plan, open
<http://127.0.0.1:19432> in your host browser and send feedback.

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
bash "$installer" --minimal --non-interactive --version v0.29.47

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
