"""Pure helpers for the sandbox image: msb image argv builders, parsers,
and legacy image recognition.

agent-circus 3.0 does not build images; it composes one from the stored
base image and the harness layers and loads it with ``msb load``. What
remains here is the argv for the ``msb image`` subcommands, the parsers
for their output, and the recognition of 2.x images, which
``image prune --legacy`` and the old-image cleanup still need.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .exceptions import ConfigurationError


@dataclass(frozen=True)
class ImageEntry:
    """One image in the msb image cache.

    :ivar reference: Full image reference.
    :ivar size_bytes: Size that msb reports, or ``None`` when msb gives
        no usable size. Images share layers in msb, so the size is
        approximate.
    """

    reference: str
    size_bytes: int | None


#: Version of the image contract between agent-circus and the sandbox
#: image: ``/init`` from s6-overlay as PID 1, the services
#: ``circus-dockerd``, ``circus-ssh-agent-bridge``, and
#: ``circus-ca-import``, and the guest paths and environment variables
#: the code uses. The version changes only when this contract changes;
#: a later check at boot reads it from the image label
#: :data:`IMAGE_API_LABEL` and treats a missing label as a version
#: before "1".
IMAGE_API_LABEL = "io.agent-circus.image-api"
IMAGE_API_VERSION = "1"

#: Repository of the agent-circus 2.x images (local builds from the
#: bundled Dockerfile.msb-agents template, which 3.0 no longer ships).
LEGACY_IMAGE_REPOSITORY = "docker.io/library/msb-agents"
#: Fixed tag of the agent-circus 2.0.0 image. Sandboxes created by that
#: release use this tag; ``image prune --legacy`` removes it.
LEGACY_IMAGE_TAG = f"{LEGACY_IMAGE_REPOSITORY}:26"

#: Number of leading hex characters of the SHA-256 in a 2.x derived
#: agent tag (see :data:`_LEGACY_DERIVED_TAG_PATTERN`).
LEGACY_IMAGE_TAG_HASH_LENGTH = 12

#: Grammar of a 2.x derived agent tag
#: (``docker.io/library/msb-agents:26-<hash>``), used to recognize such
#: images as legacy.
_LEGACY_DERIVED_TAG_PATTERN = re.compile(
    rf"{re.escape(LEGACY_IMAGE_REPOSITORY)}:26-"
    rf"[0-9a-f]{{{LEGACY_IMAGE_TAG_HASH_LENGTH}}}"
)


def build_image_inspect_args(tag: str) -> list[str]:
    """Build argv for probing the msb image cache.

    ``msb image inspect`` exits 0 when the image is cached and 1 with
    ``image not found`` on stderr otherwise.

    :param tag: Image reference to probe.
    :returns: Argv list.
    """
    return ["image", "inspect", tag]


def build_load_args(tar_path: str) -> list[str]:
    """Build argv for ``msb load``.

    :param tar_path: Docker-archive tar to import (the composite image
        archive).
    :returns: Argv list.
    """
    return ["load", "--input", tar_path]


def build_image_list_args() -> list[str]:
    """Build argv for listing locally cached images.

    :returns: Argv list producing machine-readable output.
    """
    return ["image", "list", "--format", "json"]


def build_image_remove_args(reference: str) -> list[str]:
    """Build argv for removing one cached image.

    Never sends ``-f``: msb then refuses to remove an image that a
    sandbox (also a stopped one) still uses, which agent-circus treats
    as "keep" instead of forcing.

    :param reference: Full image reference to remove.
    :returns: Argv list for :class:`agent_circus.msb.MsbInvoker`.
    """
    return ["image", "remove", reference]


def parse_image_entries(output: str) -> list[ImageEntry]:
    """Parse ``msb image list --format json`` output with sizes.

    Entries without a non-empty string ``reference`` field are skipped,
    so a schema change cannot crash the caller. A missing or non-integer
    ``size_bytes`` gives ``None`` (a boolean is not an integer here).

    :param output: Raw stdout of ``msb image list --format json``.
    :returns: The entries in document order.
    :raises ConfigurationError: If the output is not valid JSON or not a
        JSON array.
    """
    try:
        document = json.loads(output)
    except json.JSONDecodeError as e:
        raise ConfigurationError(f"Cannot parse msb image list output: {e}") from e
    if not isinstance(document, list):
        raise ConfigurationError("msb image list output is not a JSON array")
    entries: list[ImageEntry] = []
    for item in document:
        if not isinstance(item, dict):
            continue
        reference = item.get("reference")
        if not isinstance(reference, str) or not reference:
            continue
        size = item.get("size_bytes")
        if isinstance(size, bool) or not isinstance(size, int):
            size = None
        entries.append(ImageEntry(reference=reference, size_bytes=size))
    return entries


def parse_image_list_output(output: str) -> list[str]:
    """Parse ``msb image list --format json`` output.

    :param output: Raw stdout of ``msb image list --format json``.
    :returns: The ``reference`` values in document order.
    :raises ConfigurationError: If the output is not valid JSON or not a
        JSON array.
    """
    return [entry.reference for entry in parse_image_entries(output)]


def is_legacy_agent_image(reference: str) -> bool:
    """Return whether the reference is an agent-circus 2.x image tag.

    Legacy means: the 2.0.0 tag (:data:`LEGACY_IMAGE_TAG`) or a derived
    agent tag (``docker.io/library/msb-agents:26-<hash>``).
    agent-circus 3.0 tags and foreign tags are not legacy.

    :param reference: Image reference from ``msb image list``.
    :returns: ``True`` for a legacy 2.x tag.
    """
    return reference == LEGACY_IMAGE_TAG or bool(
        _LEGACY_DERIVED_TAG_PATTERN.fullmatch(reference)
    )
