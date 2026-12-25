"""Tooling for OCI images: pull public images from a container registry,
cache their blobs, and write docker-archive files that ``msb load``
accepts.

The package uses only the Python standard library and raises
:class:`~agent_circus.exceptions.OciError` for every failure.
"""

from __future__ import annotations
