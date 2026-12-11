"""The stored base image for the harness installer.

The installer sandbox boots from the base image. Pulling the base on
every install would need the network and would be slow, so a pulled
base is stored (state file plus blob cache) and reused until it is no
longer usable: another reference, another platform, an unsupported
image-api, or a missing blob. Only then is the base pulled again.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_circus.exceptions import OciError
from agent_circus.images import build_image_inspect_args, build_load_args
from agent_circus.msb import MsbInvoker
from agent_circus.oci.archive import KnownLayer, write_docker_archive
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.platform import host_platform
from agent_circus.oci.reference import ImageReference, parse_reference
from agent_circus.oci.registry import PulledImage, RegistryClient, cached_image
from agent_circus.oci.state import (
    IMAGE_API_LABEL,
    BaseImageState,
    ImageApiVersion,
    image_api_of,
    image_api_supported,
    load_base_state,
    parse_image_api,
    save_base_state,
)

logger = logging.getLogger(__name__)

#: Lowest image-api version of the base that agent-circus supports.
MIN_IMAGE_API = parse_image_api("1.0.0")
#: Repository of the stored base in the msb image cache.
BASE_TAG_REPOSITORY = "localhost/agent-circus-base"


@dataclass(frozen=True)
class StoredBase:
    """The base image that the installer uses.

    :ivar image: The pulled image; its blobs are in the blob cache.
    :ivar image_api: Image-api version from the base label.
    :ivar pulled: ``True`` when this call pulled the image from the
        registry.
    """

    image: PulledImage
    image_api: ImageApiVersion
    pulled: bool

    @property
    def arch(self) -> str:
        """Return the architecture part of the platform, ``amd64``."""
        return self.image.platform.partition("/")[2]

    @property
    def msb_tag(self) -> str:
        """Return the tag of the stored base in the msb image cache."""
        hex12 = self.image.manifest_digest.removeprefix("sha256:")[:12]
        return f"{BASE_TAG_REPOSITORY}:{hex12}"


def _format_image_api(version: ImageApiVersion) -> str:
    """Return the RFC-style text of an image-api version.

    :param version: Parsed version.
    :returns: ``"<major>.<minor>.<patch>"`` plus ``-<prerelease>`` when
        the version has a pre-release suffix.
    """
    text = f"{version.major}.{version.minor}.{version.patch}"
    if version.prerelease:
        text += f"-{version.prerelease}"
    return text


def stored_base(
    reference: str,
    cache: BlobCache,
    state_path: Path,
    *,
    platform: str | None = None,
) -> StoredBase | None:
    """Return the stored base when it is usable, without the network.

    Usable means: the state file loads, it names the configured
    reference and platform, its image-api is supported, and the blob
    cache holds the manifest, the config, and every layer.

    :param reference: Configured base image reference.
    :param cache: Blob cache that holds the base blobs.
    :param state_path: Path of the base image state file.
    :param platform: Platform of the base; defaults to the host
        platform.
    :returns: The stored base, or ``None`` when no usable base is
        stored.
    """
    platform = platform or host_platform()
    state = load_base_state(state_path)
    if state is None:
        logger.debug("No usable base image state at %s", state_path)
        return None
    if state.reference != reference or state.platform != platform:
        logger.debug(
            "Stored base %s (%s) does not match %s (%s)",
            state.reference,
            state.platform,
            reference,
            platform,
        )
        return None
    try:
        image_api = parse_image_api(state.image_api)
    except OciError as error:
        logger.debug("Stored base image-api is invalid: %s", error)
        return None
    if not image_api_supported(image_api, MIN_IMAGE_API):
        logger.debug("Stored base image-api %s is not supported", state.image_api)
        return None
    image = cached_image(
        cache, parse_reference(reference), state.manifest_digest, platform
    )
    if image is None:
        return None
    return StoredBase(image=image, image_api=image_api, pulled=False)


def ensure_stored_base(
    reference: str,
    cache: BlobCache,
    state_path: Path,
    *,
    platform: str | None = None,
    client_factory: Callable[[ImageReference], RegistryClient] = RegistryClient,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> StoredBase:
    """Return a usable stored base, pulling the base when needed.

    The pull checks the image-api label before the state file is
    written, so a rejected base leaves no state behind.

    :param reference: Configured base image reference.
    :param cache: Blob cache that receives the base blobs.
    :param state_path: Path of the base image state file.
    :param platform: Platform to pull; defaults to the host platform.
    :param client_factory: Builds the registry client for the reference;
        tests inject a client for a fake registry.
    :param now: Time source for the ``pulled_at`` field.
    :returns: The stored or freshly pulled base.
    :raises OciError: When the pull fails, the base has no image-api
        label, or its image-api is not supported.
    """
    stored = stored_base(reference, cache, state_path, platform=platform)
    if stored is not None:
        return stored
    platform = platform or host_platform()
    client = client_factory(parse_reference(reference))
    image = client.pull(cache, platform)
    version = image_api_of(image.config)
    if version is None:
        raise OciError(f"The base image {reference} has no {IMAGE_API_LABEL} label.")
    if not image_api_supported(version, MIN_IMAGE_API):
        raise OciError(
            f"The base image {reference} has image-api {version}, but this "
            f"agent-circus needs {MIN_IMAGE_API.major}.x, at least "
            f"{MIN_IMAGE_API}."
        )
    save_base_state(
        state_path,
        BaseImageState(
            reference=reference,
            manifest_digest=image.manifest_digest,
            platform=platform,
            image_api=_format_image_api(version),
            pulled_at=now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )
    return StoredBase(image=image, image_api=version, pulled=True)


def ensure_base_loaded(
    invoker: MsbInvoker, base: StoredBase, cache: BlobCache, tar_dir: Path
) -> str:
    """Make the stored base available in the msb image cache.

    The stored base is loaded under a tag that names its manifest
    digest, so a re-pulled base gets a different tag. When the tag
    already exists, nothing is loaded.

    :param invoker: Invoker bound to the resolved msb binary.
    :param base: The stored base.
    :param cache: Blob cache that holds the base blobs.
    :param tar_dir: Directory for the temporary docker-archive.
    :returns: The msb tag of the stored base.
    :raises MsbCommandError: When ``msb load`` fails; the temporary
        archive is removed in that case.
    """
    probe = invoker.run(build_image_inspect_args(base.msb_tag), check=False)
    if probe.returncode == 0:
        return base.msb_tag
    tar_dir.mkdir(parents=True, exist_ok=True)
    hex12 = base.image.manifest_digest.removeprefix("sha256:")[:12]
    archive = tar_dir / f"agent-circus-base-{hex12}.tar"
    try:
        write_docker_archive(
            archive,
            base.image.config,
            [
                KnownLayer(cache.path(digest), digest)
                for digest in base.image.layer_digests
            ],
            base.msb_tag,
        )
        invoker.run(build_load_args(str(archive)))
    finally:
        archive.unlink(missing_ok=True)
    return base.msb_tag
