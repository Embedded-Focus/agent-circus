# agent-circus-base

## What this image is

This image is the base of agent-circus sandboxes. agent-circus runs coding
agents inside micro-VMs (sandboxes). The base image holds the shared tools
and the system services. It holds no agent harness (no Claude Code, Codex,
OpenCode, or Pi). agent-circus adds the harnesses as image layers on the
user's machine, on top of this image.

## Contents

The image contains:

- s6-overlay (init system and service supervisor)
- Debian 13 (trixie) slim userland with the tools from the apt line in the
  Dockerfile (git, jq, ripgrep, fd, openssh-client, socat, and others)
- uv and Python 3.14
- Node.js 26
- Docker engine and Docker CLI
- the `skills` CLI
- the services `circus-ca-import`, `circus-ssh-agent-bridge`, and
  `circus-dockerd`, supervised by s6-overlay
- the empty folder `/opt/harnesses`; agent-circus adds one image layer per
  harness below this folder

## Versions

The base image has its own semantic version, for example `1.0.0`. It is
independent of the agent-circus package version on PyPI. The label
`io.agent-circus.image-api` carries the version.

| Part | When it goes up | Effect for users |
| --- | --- | --- |
| Major | Something that harness layers or agent-circus depend on breaks: Node.js major version, Debian release (glibc), `/opt/harnesses` layout, a renamed or removed `circus-*` service | Ask first (or `--yes`), reinstall all harness layers, re-create sandboxes |
| Minor | Something is added and nothing breaks: a tool, a service, an environment variable | Compose again from cached layers (seconds), re-create the sandbox |
| Patch | Security updates, package updates | Same as minor |

The image tags on ghcr.io follow the semantic version. A final release
`1.4.2` gets the tags `1`, `1.4`, and `1.4.2`. A pre-release such as
`1.0.0-rc.1` gets only its full version as a tag, so it never moves `1`
or `1.0`.

## Verify the signature

The publish workflow signs each image with cosign (keyless). To check a
pulled image, run:

```bash
cosign verify ghcr.io/embedded-focus/agent-circus-base:<version> \
  --certificate-identity-regexp '^https://github.com/Embedded-Focus/agent-circus/\.github/workflows/publish-base-image\.yml@refs/tags/base-v' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Licenses and source code

The image contains software under many licenses. The license files are in
the image, for example under `/usr/share/doc/*/copyright`. For the Debian
packages, `/usr/share/doc/agent-circus-base/packages.tsv` in the image
lists package, version, source package, and source version. Each GitHub
release `base-v<version>` has the same list per architecture as an asset.

The source of a Debian package is at
`https://snapshot.debian.org/package/<source package>/<source version>/`.

## Release (maintainers)

Push a tag `base-v<version>` on a commit of `develop` or `main`. The
workflow `publish-base-image.yml` builds the image for amd64 and arm64,
pushes it to ghcr.io, signs it, and creates the GitHub release. A new
package on ghcr.io starts private; an organization admin must make the
package `agent-circus-base` public once on GitHub.
