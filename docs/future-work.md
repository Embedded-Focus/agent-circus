# Future Work

This page collects ideas for later releases of agent-circus. The ideas
are plans, not promises. Their order, their details, and the names of
commands and configuration keys can change.

## Prebuilt Base Image and Harnesses on Demand

### Today

Before the first sandbox starts, agent-circus builds the sandbox image
on your host. The image contains the Linux system, the services of
agent-circus, and the four agent harnesses (Pi, OpenCode, Claude Code,
and Codex). The build needs Podman or Docker, about 7 GB of free disk
space, and a few minutes. New harness versions come only with a new
release of agent-circus and a new image build.

### The Plan

The image and the harnesses become separate:

- agent-circus downloads a prebuilt base image from the GitHub
  Container Registry (ghcr.io). The base image contains the Linux
  system and the services of agent-circus, but no agent harness.
- You install only the harnesses that you use. agent-circus installs
  them into a store on the host, in the same way as
  [system skills](agents.md#system-skills). A short-lived sandbox runs
  the installer, so the host needs no Node.js.
- Each sandbox mounts the store read-only. Agents in the sandbox cannot
  change the harnesses.
- You update a harness without a new release of agent-circus and
  without a new image, for example with a command such as
  `agent-circus harnesses update`.

For you, this has these results:

- The default image needs no Podman or Docker on the host. A local
  build stays possible for your own Dockerfile.
- The first start downloads the base image instead of a 7 GB build.
- A harness update downloads only that harness. It needs no new image
  build.

### Why the Harnesses Stay Out of the Image

The license of Claude Code does not allow others to distribute copies
of it. A public image with Claude Code inside distributes such
copies. With an installation on demand, each user downloads the
harnesses from their publishers, as with the local build today.

### Preparation in 2.0.0

The image of agent-circus 2.0.0 carries the label
`io.agent-circus.image-api="1"`. The label names the version of the
contract between agent-circus and the image. The contract covers the
services and paths that agent-circus expects in the sandbox. A later
release reads this label and tells you when an image does not fit the
installed agent-circus.

### Open Questions

- Can msb download an image from a registry directly, or must
  agent-circus download it and import it as today?
- Which processor architectures does the base image cover: `amd64`
  only, or also `arm64`?
- How does a user pin harness versions, and how does agent-circus keep
  pinned defaults?
