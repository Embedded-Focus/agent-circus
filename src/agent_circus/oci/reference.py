"""Parsing of OCI image references such as ``ghcr.io/o/r:1``."""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent_circus.exceptions import OciError

DOCKER_HUB_REGISTRY = "registry-1.docker.io"

DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class ImageReference:
    """A parsed image reference such as ``ghcr.io/o/r:1``.

    :ivar registry: Registry host, for example ``ghcr.io`` or
        ``registry-1.docker.io``.
    :ivar repository: Repository path under the registry, for example
        ``library/node``.
    :ivar tag: Tag of the image, or ``None`` when the reference names
        the image only by digest.
    :ivar digest: ``sha256:...`` digest of the image, or ``None``.
    """

    registry: str
    repository: str
    tag: str | None
    digest: str | None

    @property
    def reference(self) -> str:
        """Name of the image on the registry: the digest when set, else the tag."""
        return self.digest if self.digest is not None else (self.tag or "latest")

    def __str__(self) -> str:
        """Format the reference as ``registry/repository[:tag][@digest]``."""
        text = f"{self.registry}/{self.repository}"
        if self.tag is not None:
            text = f"{text}:{self.tag}"
        if self.digest is not None:
            text = f"{text}@{self.digest}"
        return text


def parse_reference(text: str) -> ImageReference:
    """Parse an image reference into registry, repository, tag, and digest.

    The first path part is the registry when it contains a dot or a
    colon, or equals ``localhost``. Otherwise the registry is Docker
    Hub; a Docker Hub repository without a slash gets the ``library/``
    prefix, and ``docker.io`` and ``index.docker.io`` become
    ``registry-1.docker.io``. Without a tag and a digest the tag is
    ``latest``.

    :param text: Reference such as ``ghcr.io/o/r:1``, ``node:26-slim``,
        or ``localhost:5000/a/b``.
    :returns: The parsed reference.
    :raises OciError: When the text is empty, contains upper-case
        characters, has an empty part, or carries a malformed digest.
    """
    if not text:
        raise OciError("Invalid image reference '': the reference is empty")
    name, sep, digest = text.partition("@")
    if not name:
        raise OciError(f"Invalid image reference {text!r}: the repository is empty")
    if sep and not DIGEST_PATTERN.fullmatch(digest):
        raise OciError(f"Invalid image reference {text!r}: the digest is malformed")

    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = "docker.io", name

    tag: str | None = None
    if ":" in path.rsplit("/", 1)[-1]:
        path, _, found = path.rpartition(":")
        if not found:
            raise OciError(f"Invalid image reference {text!r}: the tag is empty")
        tag = found
    if not path or "/" in (path[0], path[-1]) or "//" in path:
        raise OciError(
            f"Invalid image reference {text!r}: the repository has an empty part"
        )

    if registry.lower() != registry or path.lower() != path:
        raise OciError(
            f"Invalid image reference {text!r}: image names must be lower case"
        )

    if registry in ("docker.io", "index.docker.io"):
        registry = DOCKER_HUB_REGISTRY
        if "/" not in path:
            path = f"library/{path}"

    return ImageReference(
        registry=registry,
        repository=path,
        tag=tag if tag is not None else ("latest" if not sep else None),
        digest=digest if sep else None,
    )
