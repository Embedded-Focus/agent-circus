"""The composite image: stored base plus the selected harness layers.

The composite image is what sandboxes boot in 3.0. Its tag is a hash
over the base manifest digest and the layer keys, so the same base with
the same layers always gives the same tag. The current tag can be
computed without the network and without msb when the stored base is
usable and every selected layer is in the cache.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_circus.base_image import PullPolicy, StoredBase, obtain_base, stored_base
from agent_circus.composite_index import (
    CompositeEntry,
    default_composite_index_path,
    record_composite,
)
from agent_circus.config import AgentCircusConfig
from agent_circus.exceptions import HarnessError
from agent_circus.harness import SelectedHarnesses
from agent_circus.harness_installer import install_layers
from agent_circus.images import (
    build_image_inspect_args,
    build_load_args,
)
from agent_circus.layers import LayerCache, LayerRecord, layer_cache_dir
from agent_circus.msb import MsbInvoker
from agent_circus.oci.archive import KnownLayer
from agent_circus.oci.blobs import BlobCache, default_blob_cache_dir
from agent_circus.oci.compose import write_composite_archive
from agent_circus.oci.state import default_state_path
from agent_circus.utils import image_tar_dir

logger = logging.getLogger(__name__)

#: Repository of the composite image in the msb image cache.
COMPOSITE_REPOSITORY = "localhost/agent-circus"
#: Label that names the harnesses and their layer keys in the image.
HARNESSES_LABEL = "io.agent-circus.harnesses"

#: Tag patterns of the agent-circus 3.0 images in the msb cache.
_COMPOSITE_TAG_PATTERN = re.compile(re.escape(COMPOSITE_REPOSITORY) + r":[0-9a-f]{12}")
_BASE_TAG_PATTERN = re.compile(r"localhost/agent-circus-base:[0-9a-f]{12}")


def composite_tag(base_manifest_digest: str, layers: Sequence[tuple[str, str]]) -> str:
    """Return the composite tag for a base and its harness layers.

    The tag hashes the layer diff_ids, not the layer keys: a ``latest``
    pin keeps its key after a refresh, but the layer content changes.
    With the diff_id in the tag, a refreshed layer gets a new composite
    image instead of silently reusing the old one.

    :param base_manifest_digest: Manifest digest of the stored base.
    :param layers: ``(harness name, layer diff_id)`` pairs; sorted by
        name before hashing, so the order does not matter.
    :returns: ``localhost/agent-circus:<hash12>``.
    """
    ordered = sorted(layers)
    payload = (
        base_manifest_digest
        + "\n"
        + "\n".join(f"{name}={key}" for name, key in ordered)
    )
    digest = hashlib.sha256(payload.encode()).hexdigest()
    return f"{COMPOSITE_REPOSITORY}:{digest[:12]}"


def harnesses_label(layers: Sequence[tuple[str, str]]) -> str:
    """Return the value of the harnesses label for the composite image.

    The label names the layers for people, so it keeps the short keys
    (a pair may carry a key or a diff_id; both are shortened).
    :returns: ``name=<key12>`` pairs in name order, joined with commas;
        an empty string when no harness is selected.
    """
    return ",".join(f"{name}={key[:12]}" for name, key in sorted(layers))


@dataclass(frozen=True)
class CompositeStatus:
    """Whether the current composite image is prepared, and why not.

    :ivar tag: The composite tag, or ``None`` when it cannot be
        computed.
    :ivar base: The stored base, or ``None`` when no usable base is
        stored.
    :ivar missing_layers: Names of the selected harnesses whose layer
        is not in the cache; only filled when ``tag`` is ``None`` and a
        base is stored.
    :ivar unsupported: Names of the harnesses that do not support the
        image-api of the stored base; only filled when ``tag`` is
        ``None`` and a base is stored.
    """

    tag: str | None
    base: StoredBase | None
    missing_layers: tuple[str, ...]
    unsupported: tuple[str, ...]


def composite_status(
    config: AgentCircusConfig,
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
) -> CompositeStatus:
    """Return whether the composite image is prepared, and why not.

    The status is only known when the stored base is usable and every
    selected harness supports its image-api and has its layer in the
    cache. The function never uses the network and never runs msb;
    every problem becomes a status field instead of an error.

    :param config: Resolved agent-circus configuration.
    :param harnesses: The selected harnesses.
    :param environ: Environment mapping for the cache and state paths.
    :returns: The composite status.
    """
    from agent_circus.layers import compute_layer_key

    base = stored_base_for(config, environ)
    if base is None:
        return CompositeStatus(tag=None, base=None, missing_layers=(), unsupported=())
    unsupported = tuple(
        selected.name
        for selected in harnesses.harnesses
        if not selected.definition.supports_image_api(base.image_api)
    )
    if unsupported:
        return CompositeStatus(
            tag=None, base=base, missing_layers=(), unsupported=unsupported
        )
    cache = LayerCache(layer_cache_dir(environ))
    missing: list[str] = []
    layers: list[tuple[str, str]] = []
    for selected in harnesses.harnesses:
        try:
            key = compute_layer_key(
                selected.definition.path,
                selected.name,
                selected.versions,
                base.image_api.major,
                base.arch,
            )
        except HarnessError:
            # The key cannot be computed, so the layer cannot be
            # prepared; the doctor warning names the harness.
            missing.append(selected.name)
            continue
        record = cache.get(key)
        if record is None:
            missing.append(selected.name)
            continue
        layers.append((selected.name, record.diff_id))
    if missing:
        return CompositeStatus(
            tag=None,
            base=base,
            missing_layers=tuple(sorted(missing)),
            unsupported=(),
        )
    return CompositeStatus(
        tag=composite_tag(base.image.manifest_digest, layers),
        base=base,
        missing_layers=(),
        unsupported=(),
    )


def current_composite_tag(
    config: AgentCircusConfig,
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the composite tag of the current configuration, or ``None``.

    The tag is only known when the stored base is usable, every selected
    harness supports its image-api, and every layer is in the cache.
    The function never uses the network and never runs msb; every
    problem only logs at debug level and answers ``None``.

    :param config: Resolved agent-circus configuration.
    :param harnesses: The selected harnesses.
    :param environ: Environment mapping for the cache and state paths.
    :returns: The composite tag, or ``None`` when it is unknown.
    """
    return composite_status(config, harnesses, environ).tag


def current_layer_keys(
    config: AgentCircusConfig,
    harnesses: SelectedHarnesses,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str] | None:
    """Return the layer keys of the current configuration, or ``None``.

    The keys are only known when a usable base is stored and every
    layer key can be computed. The function never uses the network and
    never runs msb; every problem only logs at debug level and answers
    ``None``.

    :param config: Resolved agent-circus configuration.
    :param harnesses: The selected harnesses.
    :param environ: Environment mapping for the cache and state paths.
    :returns: The layer keys, or ``None`` when they are unknown.
    """
    base = stored_base_for(config, environ)
    if base is None:
        return None
    try:
        return frozenset(_layer_keys(harnesses, base).values())
    except HarnessError as error:
        logger.debug("Cannot compute a layer key: %s", error)
        return None


def stored_base_for(
    config: AgentCircusConfig, environ: Mapping[str, str] | None = None
) -> StoredBase | None:
    """Return the stored base of the configuration without the network.

    :param config: Resolved agent-circus configuration.
    :param environ: Environment mapping for the cache and state paths.
    :returns: The stored base, or ``None`` when none is usable.
    """
    return stored_base(
        config.image.base,
        BlobCache(default_blob_cache_dir(environ)),
        default_state_path(environ),
    )


@dataclass(frozen=True)
class PreparedImage:
    """The result of a composite image preparation.

    :ivar tag: The composite tag.
    :ivar base_tag: The msb tag of the loaded base, or ``None`` when the
        base was not loaded into msb in this call (no layer was
        missing).
    :ivar loaded: ``False`` when the composite tag was already in the
        msb image cache.
    :ivar installed: The layer records that were installed in this
        call; empty when every layer came from the cache.
    """

    tag: str
    base_tag: str | None
    loaded: bool
    installed: tuple[LayerRecord, ...]


def prepare_composite_image(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    harnesses: SelectedHarnesses,
    policy: PullPolicy,
    *,
    confirm_major_change: Callable[[str, str], bool] | None = None,
    tar_dir: Path | None = None,
    progress: Callable[[str], None] | None = None,
    environ: Mapping[str, str] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PreparedImage:
    """Pull the base, install missing layers, and load the composite image.

    The composite tag is computed from the base and the layer keys. When
    msb already holds it, nothing is loaded. Otherwise the archive is
    written from the base layers and the harness layers (with known
    diff_ids, so the plain tars are not hashed again), loaded, and
    deleted.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param harnesses: The selected harnesses.
    :param policy: Pull policy for the base.
    :param confirm_major_change: Called on a base major change; it
        returns whether the change is accepted.
    :param tar_dir: Directory for the temporary archive; ``None`` uses
        the environment-based default.
    :param progress: Called with finished progress lines.
    :param environ: Environment mapping for the cache and state paths.
    :param now: Time source for the archive creation timestamp.
    :returns: The description of the prepared image.
    :raises OciError: When the base cannot be pulled or the archive
        cannot be written or loaded.
    :raises HarnessError: When a harness does not support the base or a
        key cannot be computed.
    :raises HarnessInstallError: When a layer install fails.
    :raises BaseChangeDeclined: When a major change was not accepted.
    """

    def report(line: str) -> None:
        if progress is not None:
            progress(line)

    blob_cache = BlobCache(default_blob_cache_dir(environ))
    base = obtain_base(
        config.image.base,
        blob_cache,
        default_state_path(environ),
        policy,
        confirm_major_change=confirm_major_change,
    )
    if base.pulled:
        report(f"Pulled base image {config.image.base} (image-api {base.image_api}).")
    cache = LayerCache(layer_cache_dir(environ))
    # Remember the cached layer contents before the install: a record
    # with a diff_id that was not cached before was installed in this
    # call (a refresh with the same key gets another diff_id).
    cached_before = {
        record.diff_id
        for key in _layer_keys(harnesses, base).values()
        if (record := cache.get(key)) is not None
    }
    records = install_layers(
        invoker,
        config,
        list(harnesses.harnesses),
        base,
        cache,
        blob_cache,
        tar_dir=tar_dir,
        progress=report,
        environ=environ,
    )
    # install_layers returns the record of every given harness; the ones
    # installed in this call are exactly those with a diff_id that was
    # not cached before.
    installed = tuple(
        record
        for name, record in sorted(records.items())
        if record.diff_id not in cached_before
    )
    tag = composite_tag(
        base.image.manifest_digest,
        [(name, record.diff_id) for name, record in sorted(records.items())],
    )
    probe = invoker.run(build_image_inspect_args(tag), check=False)
    if probe.returncode == 0:
        _record_composite_entry(environ, now, tag, base, records)
        return PreparedImage(tag=tag, base_tag=None, loaded=False, installed=installed)
    hex12 = tag.split(":", 1)[1]
    archive_dir = image_tar_dir(tar_dir, environ)
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive = archive_dir / f"agent-circus-{hex12}.tar"
    try:
        write_composite_archive(
            archive,
            base.image,
            blob_cache,
            [
                KnownLayer(cache.tar_path(record.key), record.diff_id)
                for name, record in sorted(records.items())
            ],
            tag=tag,
            labels={
                HARNESSES_LABEL: harnesses_label(
                    [(name, record.key) for name, record in sorted(records.items())]
                )
            },
            created=now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            history_comments=[
                f"agent-circus harness {name} ({record.key[:12]})"
                for name, record in sorted(records.items())
            ],
        )
        report(f"Loading image {tag} ...")
        invoker.run(build_load_args(str(archive)))
    finally:
        archive.unlink(missing_ok=True)
    _record_composite_entry(environ, now, tag, base, records)
    return PreparedImage(
        tag=tag, base_tag=base.msb_tag, loaded=True, installed=installed
    )


def _record_composite_entry(
    environ: Mapping[str, str] | None,
    now: Callable[[], datetime],
    tag: str,
    base: StoredBase,
    records: Mapping[str, LayerRecord],
) -> None:
    """Record a loaded composite image in the composite index (best effort).

    Called on both success paths of :func:`prepare_composite_image`, so
    images made before this phase also get an entry when they are found
    in the msb cache. :func:`record_composite` never raises, so a broken
    index only logs a warning.

    :param environ: Environment mapping for the index path.
    :param now: Time source for the ``recorded_at`` field.
    :param tag: The composite tag.
    :param base: The stored base the image was composed from.
    :param records: Harness name -> layer record of the image.
    """
    record_composite(
        default_composite_index_path(environ),
        CompositeEntry(
            tag=tag,
            base_manifest_digest=base.image.manifest_digest,
            layers={name: record.key for name, record in records.items()},
            recorded_at=now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )


def _layer_keys(harnesses: SelectedHarnesses, base: StoredBase) -> dict[str, str]:
    """Compute the layer key of every selected harness.

    :param harnesses: The selected harnesses.
    :param base: The stored base.
    :returns: Harness name -> layer key.
    :raises HarnessError: When a key cannot be computed.
    """
    from agent_circus.layers import compute_layer_key

    return {
        selected.name: compute_layer_key(
            selected.definition.path,
            selected.name,
            selected.versions,
            base.image_api.major,
            base.arch,
        )
        for selected in harnesses.harnesses
    }


def agent_circus_image_kind(reference: str) -> str | None:
    """Return the kind of an agent-circus 3.0 image tag.

    :param reference: Image reference from ``msb image list``.
    :returns: ``"composite"`` for ``localhost/agent-circus:<hash12>``,
        ``"base"`` for ``localhost/agent-circus-base:<hash12>``, or
        ``None`` for a foreign tag (including 2.x tags).
    """
    if _COMPOSITE_TAG_PATTERN.fullmatch(reference):
        return "composite"
    if _BASE_TAG_PATTERN.fullmatch(reference):
        return "base"
    return None


def outdated_agent_circus_images(
    references: Sequence[str], keep: Collection[str]
) -> list[str]:
    """Return the agent-circus 3.0 images that no longer need to be kept.

    Only composite and base tags of agent-circus 3.0 are returned. 2.x
    images (``docker.io/library/msb-agents``) and foreign tags are never
    returned: an installed 2.x agent-circus may still need them.

    :param references: Image references from the msb image cache.
    :param keep: References that stay.
    :returns: The outdated references, in input order, without
        duplicates.
    """
    seen: set[str] = set()
    outdated: list[str] = []
    for reference in references:
        if reference in keep or reference in seen:
            continue
        if _COMPOSITE_TAG_PATTERN.fullmatch(reference) or _BASE_TAG_PATTERN.fullmatch(
            reference
        ):
            seen.add(reference)
            outdated.append(reference)
    return outdated
