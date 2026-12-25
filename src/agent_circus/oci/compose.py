"""Composition of a pulled base image with extra harness layers."""

from __future__ import annotations

import copy
import gzip
import hashlib
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_circus.exceptions import OciError
from agent_circus.oci.archive import KnownLayer, write_docker_archive
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.registry import PulledImage

logger = logging.getLogger(__name__)

_CHUNK = 1 << 20

_GZIP_MAGIC = b"\x1f\x8b"


def layer_diff_id(path: Path) -> str:
    """Return the diff_id of a layer file: the SHA-256 of its uncompressed
    content.

    A file that starts with the gzip magic bytes is decompressed while
    hashing; any other file is hashed as it is. The content is read in
    chunks and never held in memory.

    :param path: Layer file, gzip-compressed or plain tar.
    :returns: ``sha256:<hex>`` of the uncompressed content.
    :raises OciError: When the file cannot be read or a gzip stream is
        truncated.
    """
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as raw:
            head = raw.read(2)
            raw.seek(0)
            if head == _GZIP_MAGIC:
                with gzip.open(raw, "rb") as stream:
                    while chunk := stream.read(_CHUNK):
                        hasher.update(chunk)
            else:
                while chunk := raw.read(_CHUNK):
                    hasher.update(chunk)
    except EOFError as error:
        raise OciError(
            f"Cannot read the layer file {path}: the gzip stream is truncated"
        ) from error
    except OSError as error:
        raise OciError(f"Cannot read the layer file {path}: {error}") from error
    return f"sha256:{hasher.hexdigest()}"


def compose_config(
    base_config: Mapping[str, Any],
    extra_diff_ids: Sequence[str],
    *,
    labels: Mapping[str, str],
    created: str,
    history_comments: Sequence[str],
) -> dict[str, Any]:
    """Build the image config of a composite image.

    The base config is deep-copied, so the caller's mapping is not
    changed. One diff_id is appended to ``rootfs.diff_ids`` per extra
    layer, and one history entry per extra layer. The labels are merged
    into ``config.Labels``; a label in ``labels`` wins over a base label.

    :param base_config: Image config JSON of the base image.
    :param extra_diff_ids: diff_ids of the extra layers, in layer order.
    :param labels: Labels to set on the composite image.
    :param created: Creation timestamp of the composite image as an RFC
        3339 string, for example ``2026-12-06T00:00:00Z``.
    :param history_comments: One comment per extra layer, in the same
        order; it lands in the ``comment`` field of the history entry.
    :returns: The image config of the composite image.
    :raises ValueError: When ``extra_diff_ids`` and
        ``history_comments`` have different lengths.
    """
    if len(extra_diff_ids) != len(history_comments):
        raise ValueError(
            "extra_diff_ids and history_comments must have the same length: "
            f"{len(extra_diff_ids)} != {len(history_comments)}"
        )
    config = copy.deepcopy(dict(base_config))
    rootfs = config.get("rootfs")
    if not isinstance(rootfs, dict):
        rootfs = {}
        config["rootfs"] = rootfs
    rootfs.setdefault("type", "layers")
    diff_ids = rootfs.get("diff_ids")
    if not isinstance(diff_ids, list):
        diff_ids = []
        rootfs["diff_ids"] = diff_ids
    diff_ids.extend(extra_diff_ids)
    history = config.setdefault("history", [])
    for comment in history_comments:
        history.append(
            {
                "created": created,
                "created_by": "agent-circus",
                "comment": comment,
            }
        )
    image_config = config.get("config")
    if not isinstance(image_config, dict):
        image_config = {}
        config["config"] = image_config
    merged = image_config.get("Labels")
    if not isinstance(merged, dict):
        merged = {}
    merged.update(labels)
    image_config["Labels"] = merged
    config["created"] = created
    return config


def write_composite_archive(
    out: Path,
    base: PulledImage,
    cache: BlobCache,
    extra_layers: Sequence[Path | KnownLayer],
    *,
    tag: str,
    labels: Mapping[str, str],
    created: str,
    history_comments: Sequence[str],
) -> None:
    """Write the docker-archive of a composite image.

    The archive holds the base layers from the blob cache followed by
    the extra layers. The base layers are passed with their known
    digests, so they are not hashed again. The config is built with
    :func:`compose_config` from the base config and the diff_ids of the
    extra layers.

    :param out: Path of the archive to write.
    :param base: The pulled base image; its layer blobs must be in
        ``cache``.
    :param cache: Blob cache that holds the base layer blobs.
    :param extra_layers: Layer files to append, in order. A
        :class:`KnownLayer` is written under its digest and its
        ``digest`` is used as the diff_id without hashing; that is only
        right for an uncompressed layer, where the file digest is the
        diff_id. A plain ``Path`` is hashed with
        :func:`layer_diff_id`.
    :param tag: Repository tag for the composite image.
    :param labels: Labels to set on the composite image.
    :param created: Creation timestamp as an RFC 3339 string.
    :param history_comments: One comment per extra layer, in the same
        order.
    :raises OciError: When the archive cannot be written or a base
        layer blob is missing from the cache.
    :raises ValueError: When ``extra_layers`` and ``history_comments``
        have different lengths.
    """
    extra = [
        Path(path) if not isinstance(path, KnownLayer) else path
        for path in extra_layers
    ]
    diff_ids = [
        layer.digest if isinstance(layer, KnownLayer) else layer_diff_id(layer)
        for layer in extra
    ]
    config = compose_config(
        base.config,
        diff_ids,
        labels=labels,
        created=created,
        history_comments=history_comments,
    )
    layers: list[Path | KnownLayer] = [
        KnownLayer(cache.path(digest), digest) for digest in base.layer_digests
    ]
    layers.extend(extra)
    write_docker_archive(out, config, layers, tag)
    logger.debug(
        "Wrote composite image %s with %d base and %d extra layers",
        tag,
        len(base.layer_digests),
        len(extra),
    )
