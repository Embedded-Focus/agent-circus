# Known Issues

This page lists known problems of agent-circus and of the tools that it
uses. The overview gives one line per problem. The details section
gives the symptoms, the cause, and the workaround.

## Overview

| Problem | Affected versions | Component | Workaround |
|---|---|---|---|
| [Dashboard shows no CPU, RAM, or root disk values after a host suspend](#no-resource-metrics-after-a-host-suspend) | msb 0.8.4 | msb | Restart the sandbox |

## Details

### No Resource Metrics After a Host Suspend

Affected versions: msb 0.8.4 on Linux hosts. Other versions were not
tested.

#### Symptoms

- The dashboard shows "Not available" for CPU, RAM, and root disk of a
  running sandbox. The Docker disk values are still shown.
- The dashboard shows an info hint that msb reports no metrics for the
  sandbox.
- `msb metrics <sandbox>` fails with `no metrics recorded for sandbox`,
  although the sandbox runs.
- Sandboxes that started after the last suspend show their values.

#### Cause

The dashboard reads CPU, RAM, and root disk values from
`msb metrics --format json`. The Docker disk values come from a
different source, the router in the sandbox. Each sandbox process
writes its values into a shared memory file of msb, the metrics
registry, in `/dev/shm/msb-met-<hash>-v3`. `msb metrics` reads this
file.

After the host wakes up from a suspend, the sandbox processes continue
to write their values into the registry. The process ID, the sandbox ID,
and the run ID in the registry still agree with the msb database. But
`msb metrics` ignores the values of every sandbox that ran during the
suspend. It reports only sandboxes that started after the suspend.

The exact check in msb is not known. Probably msb compares the time
from a clock that stops during a suspend with a clock that continues.
The problem is in msb, not in agent-circus or in the central proxy. The
time when the proxy started has no effect.

#### Workaround

Restart the sandbox. Run these commands in the workspace directory of
the sandbox:

``` shell
agent-circus stop && agent-circus start
```

The new sandbox process gets a new entry in the registry, and
`msb metrics` reports it again. The dashboard hint gives the same
command with the correct workspace directory.

#### Diagnosis

Run these commands on the host to make sure that you see this problem:

1. Run `msb metrics --format json`. Make sure that the running sandbox
   is not in the output.
2. Run `msb metrics <sandbox>`. Make sure that it fails with
   `no metrics recorded for sandbox`.
3. Run `journalctl | grep -E "PM: suspend (entry|exit)"`. Make sure that
   the host was suspended after the sandbox started.
