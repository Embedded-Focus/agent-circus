"""Pure helpers for the agent sandbox image: tag derivation and argv builders.

Images are built on the host with podman (preferred) or docker, saved as a
docker-archive tar, and imported into msb with ``msb load``. The default
image tag is derived from the Dockerfile content, so a changed Dockerfile
changes the tag and the next build really builds.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .config import (
    DEFAULT_IMAGE_REPOSITORY,
    DEFAULT_IMAGE_TAG_PREFIX,
    LEGACY_IMAGE_TAG,
    ImageConfig,
)
from .engines import BUILD_ENGINES
from .exceptions import ConfigurationError

DEFAULT_BUILD_TARGET = "agents"
DEFAULT_SAVE_FORMAT = "docker-archive"
DEFAULT_TAR_NAME = "msb-agents.tar"
DEFAULT_CONTEXT = "."
DEFAULT_ENGINE = "podman"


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

#: Number of leading hex characters of the Dockerfile SHA-256 used in a
#: derived tag (collision-safe for images a user creates in practice).
IMAGE_TAG_HASH_LENGTH = 12


def derive_image_tag(dockerfile: Path) -> str:
    """Derive the default image tag from a Dockerfile's content.

    The tag is ``<repository>:<prefix>-<hash>``, where ``<hash>`` are the
    first :data:`IMAGE_TAG_HASH_LENGTH` hex characters of the SHA-256 of
    the Dockerfile bytes. A changed Dockerfile therefore produces a new
    tag, which makes the next build rebuild instead of reusing the cached
    old image.

    :param dockerfile: Dockerfile whose bytes are hashed.
    :returns: The full derived image reference.
    :raises ConfigurationError: If the Dockerfile cannot be read.
    """
    try:
        digest = hashlib.sha256(dockerfile.read_bytes()).hexdigest()
    except OSError as e:
        raise ConfigurationError(f"Cannot read the Dockerfile {dockerfile}: {e}") from e
    return (
        f"{DEFAULT_IMAGE_REPOSITORY}:{DEFAULT_IMAGE_TAG_PREFIX}-"
        f"{digest[:IMAGE_TAG_HASH_LENGTH]}"
    )


def image_dockerfile_path(
    image: ImageConfig, workspace: Path, dockerfile: Path | None = None
) -> Path:
    """Return the Dockerfile that a build uses.

    Precedence: the *dockerfile* argument (``build --dockerfile``, used
    as given, relative to the current directory), then the configured
    ``[image] dockerfile`` (resolved against *workspace*, so the config
    is independent of the CLI's working directory), then the bundled
    template.

    :param image: Resolved ``[image]`` configuration.
    :param workspace: Workspace directory; base for a relative configured
        Dockerfile path.
    :param dockerfile: Optional Dockerfile path from the command line.
    :returns: Path of the Dockerfile to build.
    """
    if dockerfile is not None:
        return Path(dockerfile)
    if image.dockerfile is not None:
        return workspace / image.dockerfile
    return bundled_dockerfile_path()


def resolve_image_tag(
    image: ImageConfig,
    workspace: Path,
    *,
    tag: str | None = None,
    dockerfile: Path | None = None,
) -> str:
    """Return the image tag that build and boot commands use.

    Precedence: the *tag* argument (``build --tag``), then the configured
    ``[image] tag``, then the tag derived from the Dockerfile (see
    :func:`derive_image_tag`).

    :param image: Resolved ``[image]`` configuration.
    :param workspace: Workspace directory; base for a relative configured
        Dockerfile path (see :func:`image_dockerfile_path`).
    :param tag: Optional tag from the command line.
    :param dockerfile: Optional Dockerfile path from the command line;
        used only for the derived tag.
    :returns: The full image reference.
    :raises ConfigurationError: If the Dockerfile for a derived tag
        cannot be read.
    """
    if tag is not None:
        return tag
    if image.tag is not None:
        return image.tag
    return derive_image_tag(image_dockerfile_path(image, workspace, dockerfile))


def bundled_dockerfile_path() -> Path:
    """Return the path of the bundled ``Dockerfile.msb-agents`` template.

    The template ships inside the package (``agent_circus/templates/``), so
    this resolves both in source trees and installed wheels.

    :returns: Path to the bundled Dockerfile.
    """
    return Path(__file__).parent / "templates" / "Dockerfile.msb-agents"


def build_image_inspect_args(tag: str) -> list[str]:
    """Build argv for probing the msb image cache.

    ``msb image inspect`` exits 0 when the image is cached and 1 with
    ``image not found`` on stderr otherwise.

    :param tag: Image reference to probe.
    :returns: Argv list.
    """
    return ["image", "inspect", tag]


def build_podman_build_args(
    *,
    dockerfile: str,
    tag: str,
    platform: str | None = None,
    target: str = DEFAULT_BUILD_TARGET,
    context: str = DEFAULT_CONTEXT,
    engine: str = DEFAULT_ENGINE,
) -> list[str]:
    """Build argv for a host-side image build.

    :param dockerfile: Path to the Dockerfile.
    :param tag: Image tag to apply.
    :param platform: Optional ``--platform`` value (e.g. ``linux/amd64``).
    :param target: Multi-stage build target (the msb-agents template uses
        ``agents``).
    :param context: Build context directory.
    :param engine: Host container engine (``podman`` or ``docker``).
    :returns: Argv list.
    :raises ValueError: If *engine* is not in :data:`BUILD_ENGINES`.
    """
    if engine not in BUILD_ENGINES:
        raise ValueError(f"Unsupported engine {engine!r}")
    args = [
        engine,
        "build",
        "--file",
        dockerfile,
        "--target",
        target,
    ]
    if platform:
        args += ["--platform", platform]
    args += ["--tag", tag, context]
    return args


def build_podman_save_args(
    tag: str, tar_path: str = DEFAULT_TAR_NAME, *, engine: str = "podman"
) -> list[str]:
    """Build argv for saving an image as a docker-archive tar.

    :param tag: Image tag to save.
    :param tar_path: Output tar path.
    :param engine: Host container engine (``podman`` or ``docker``).
    :returns: Argv list.
    :raises ValueError: If *engine* is not in :data:`BUILD_ENGINES`.
    """
    if engine not in BUILD_ENGINES:
        raise ValueError(f"Unsupported engine {engine!r}")
    return [
        engine,
        "save",
        "--format",
        DEFAULT_SAVE_FORMAT,
        "--output",
        tar_path,
        tag,
    ]


def build_load_args(tar_path: str = DEFAULT_TAR_NAME) -> list[str]:
    """Build argv for ``msb load``.

    :param tar_path: Docker-archive tar to import.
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

    Legacy means: the 2.0.0 tag (``docker.io/library/msb-agents:26``) or
    a derived agent tag (``docker.io/library/msb-agents:26-<hash>``).
    Agent-circus 3.0 tags and foreign tags are not legacy.

    :param reference: Image reference from ``msb image list``.
    :returns: ``True`` for a legacy 2.x tag.
    """
    return reference == LEGACY_IMAGE_TAG or bool(
        _DERIVED_AGENT_TAG_PATTERN.fullmatch(reference)
    )


#: Derived agent tag grammar used to detect outdated images after a
#: build (see :func:`outdated_agent_images`).
_DERIVED_AGENT_TAG_PATTERN = re.compile(
    rf"{re.escape(DEFAULT_IMAGE_REPOSITORY)}:{DEFAULT_IMAGE_TAG_PREFIX}-"
    rf"[0-9a-f]{{{IMAGE_TAG_HASH_LENGTH}}}"
)


def outdated_agent_images(references: list[str], current: str) -> list[str]:
    """Select agent images that are outdated relative to *current*.

    An outdated image is the legacy agent-circus 2.0.0 tag, or a derived
    agent tag (``<repository>:<prefix>-<hash>``), except *current*.
    Foreign images (for example a user's custom tag) are never returned.

    :param references: Image references from ``msb image list``.
    :param current: The image tag agent-circus would use now.
    :returns: Outdated references in input order, without duplicates.
    """
    outdated: list[str] = []
    for reference in references:
        if reference == current:
            continue
        is_agent_tag = reference == LEGACY_IMAGE_TAG or bool(
            _DERIVED_AGENT_TAG_PATTERN.fullmatch(reference)
        )
        if is_agent_tag and reference not in outdated:
            outdated.append(reference)
    return outdated
