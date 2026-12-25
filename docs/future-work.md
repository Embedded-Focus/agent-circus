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
