# Future Work

This page collects ideas for later releases of agent-circus. The ideas
are plans, not promises. Their order, their details, and the names of
commands and configuration keys can change.

## Private Base Image Registries

The base image pull today works with public registries. A credential
provider for private registries would let a project pull its base from
a company registry (see `[image] base`).

## Private npm Registries for Harnesses

The harness installer sandbox has no way to authenticate against a
private npm registry. A `[harnesses.installer] env_passthrough` list
could pass registry credentials into the installer and write a
`.npmrc` outside the installed prefix, so the layer carries no
credentials.

## Base Image Signature Checks

The base image is pulled by digest after the first resolve, but its
cosign signature is not verified yet. agent-circus could verify the
signature of the digest before it stores the base.

## Runtime Logic in Harness Definitions

A harness definition today only installs files. A `startup.sh` in the
definition could replace the fixed runtime helpers of agent-circus and
prepare the harness on every boot.

## Progress Output for the First Build

The first `agent-circus build` can take several minutes, and the terminal
shows nothing for long periods. A new user cannot see if the command
works or hangs. These steps print no line when they start:

- The base image pull. A line appears only after the pull is complete.
- The load of the base image into msb, before the first harness install.
- The write of the image archive, before `Loading image ...`.

The harness installs print a line at the start and at the end, but
nothing in between. agent-circus could print a line before each step, and
show the downloaded size and the elapsed time in a terminal. Without a
terminal, plain lines are enough. `up` prepares the image in the same
way, so it needs the same output.
