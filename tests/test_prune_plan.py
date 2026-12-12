"""Tests for the pure prune plan (``plan_prune``)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_circus.base_image import StoredBase
from agent_circus.composite_index import CompositeEntry
from agent_circus.images import ImageEntry
from agent_circus.layers import CachedLayer, LayerListing, OrphanFile
from agent_circus.oci.blobs import BlobEntry, BlobListing, TemporaryBlob
from agent_circus.oci.platform import host_platform
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import PulledImage
from agent_circus.oci.state import parse_image_api
from agent_circus.prune import GRACE, PruneInputs, format_size, plan_prune

#: Epoch seconds far in the past (before any plausible grace window).
OLD = 1_000_000_000.0
NOW = 1_700_000_000.0
#: A file changed one minute before ``now`` is inside the grace time.
NEW = NOW - 60

REFERENCE = "ghcr.io/embedded-focus/agent-circus-base:1"
MANIFEST_DIGEST = "sha256:" + "1" * 64
CONFIG_DIGEST = "sha256:" + "2" * 64
LAYER_DIGEST = "sha256:" + "3" * 64
OTHER_BLOB_HEX = "4" * 64

BASE_TAG = f"localhost/agent-circus-base:{'1' * 12}"
TAG_IN_USE = f"localhost/agent-circus:{'a' * 12}"
TAG_CURRENT = f"localhost/agent-circus:{'b' * 12}"
TAG_OLD = f"localhost/agent-circus:{'c' * 12}"
TAG_REMOVED = f"localhost/agent-circus:{'d' * 12}"
FOREIGN_TAG = "localhost/other:cccccccccccc"
LEGACY_TAG = "docker.io/library/msb-agents:26"

KEY_CURRENT = "e" * 64
KEY_INDEXED = "f" * 64
KEY_REMOVED = "0" * 64
KEY_ORPHANED = "9" * 64


def _stored_base() -> StoredBase:
    """Build a stored base with one manifest, config, and layer blob."""
    image = PulledImage(
        reference=parse_reference(REFERENCE),
        manifest_digest=MANIFEST_DIGEST,
        platform=host_platform(),
        config_digest=CONFIG_DIGEST,
        config={},
        layer_digests=(LAYER_DIGEST,),
        layer_media_types=(),
    )
    return StoredBase(image=image, image_api=parse_image_api("1.0.0"), pulled=False)


def _entry(tag: str, layers: dict[str, str] | None = None) -> CompositeEntry:
    """Build one composite index entry."""
    return CompositeEntry(
        tag=tag,
        base_manifest_digest=MANIFEST_DIGEST,
        layers=layers if layers is not None else {"pi": KEY_INDEXED},
        recorded_at="2026-12-12T00:00:00Z",
    )


def _layer(key: str, mtime: float = OLD) -> CachedLayer:
    """Build one full cached layer."""
    return CachedLayer(
        key=key,
        tar_path=Path(f"/cache/{key}.tar"),
        record_path=Path(f"/cache/{key}.json"),
        log_path=None,
        size=100,
        mtime=mtime,
    )


def _listing(
    layers: tuple[CachedLayer, ...] = (),
    orphans: tuple[OrphanFile, ...] = (),
) -> LayerListing:
    """Build a layer listing."""
    return LayerListing(layers=layers, orphans=orphans)


def _blob(hex_part: str, mtime: float = OLD) -> BlobEntry:
    """Build one cached blob."""
    return BlobEntry(
        digest=f"sha256:{hex_part}",
        path=Path(f"/blobs/sha256/{hex_part}"),
        size=10,
        mtime=mtime,
    )


def _blob_listing(
    blobs: tuple[BlobEntry, ...] = (),
    temporary: tuple[TemporaryBlob, ...] = (),
) -> BlobListing:
    """Build a blob listing."""
    return BlobListing(blobs=blobs, temporary=temporary)


def _inputs(**overrides: Any) -> PruneInputs:
    """Build PruneInputs with defaults that keep nothing unnecessary."""
    values: dict[str, Any] = {
        "images": [],
        "images_in_use": frozenset(),
        "current_tag": None,
        "current_keys": None,
        "stored_base": None,
        "index": {},
        "layer_listing": _listing(),
        "blob_listing": _blob_listing(),
        "now": datetime.fromtimestamp(NOW, UTC),
        "legacy": False,
    }
    values.update(overrides)
    return PruneInputs(**values)


def test_format_size_uses_binary_units() -> None:
    assert format_size(0) == "0 B"
    assert format_size(512) == "512 B"
    assert format_size(12288) == "12.0 KiB"
    assert format_size(int(480.3 * 1024**2)) == "480.3 MiB"
    assert format_size(int(1.4 * 1024**3)) == "1.4 GiB"


def test_plan_keeps_images_in_use_current_tag_and_base_tag() -> None:
    inputs = _inputs(
        images=[
            ImageEntry(reference=TAG_IN_USE, size_bytes=10),
            ImageEntry(reference=TAG_CURRENT, size_bytes=20),
            ImageEntry(reference=BASE_TAG, size_bytes=30),
        ],
        images_in_use=frozenset({TAG_IN_USE}),
        current_tag=TAG_CURRENT,
        stored_base=_stored_base(),
    )
    plan = plan_prune(inputs)
    assert plan.images == ()
    assert plan.images_kept_in_use == (TAG_IN_USE,)


def test_plan_removes_unused_composite_and_base_tags() -> None:
    inputs = _inputs(
        images=[
            ImageEntry(reference=TAG_OLD, size_bytes=10),
            ImageEntry(reference=BASE_TAG, size_bytes=30),
            ImageEntry(reference=TAG_IN_USE, size_bytes=5),
        ],
        images_in_use=frozenset({TAG_IN_USE}),
    )
    plan = plan_prune(inputs)
    assert [(removal.reference, removal.size_bytes) for removal in plan.images] == [
        (TAG_OLD, 10),
        (BASE_TAG, 30),
    ]


def test_plan_never_removes_foreign_images() -> None:
    inputs = _inputs(
        images=[
            ImageEntry(reference=FOREIGN_TAG, size_bytes=1),
            ImageEntry(reference="localhost/agent-circus:short", size_bytes=1),
            ImageEntry(reference="localhost/agent-circus:eeeeeeeeeeeeee", size_bytes=1),
        ],
    )
    plan = plan_prune(inputs)
    assert plan.images == ()
    assert plan.images_kept_in_use == ()


def test_plan_removes_legacy_images_only_with_legacy_flag() -> None:
    inputs = _inputs(images=[ImageEntry(reference=LEGACY_TAG, size_bytes=7)])
    assert plan_prune(inputs).images == ()
    plan = plan_prune(
        _inputs(images=[ImageEntry(reference=LEGACY_TAG, size_bytes=7)], legacy=True)
    )
    assert [removal.reference for removal in plan.images] == [LEGACY_TAG]


def test_plan_keeps_in_use_legacy_image_with_legacy_flag() -> None:
    inputs = _inputs(
        images=[ImageEntry(reference=LEGACY_TAG, size_bytes=7)],
        images_in_use=frozenset({LEGACY_TAG}),
        legacy=True,
    )
    plan = plan_prune(inputs)
    assert plan.images == ()
    assert plan.images_kept_in_use == (LEGACY_TAG,)


def test_plan_keeps_current_layers_and_layers_of_kept_index_entries() -> None:
    inputs = _inputs(
        images=[ImageEntry(reference=TAG_CURRENT, size_bytes=10)],
        current_tag=TAG_CURRENT,
        current_keys=frozenset({KEY_CURRENT}),
        index={TAG_CURRENT: _entry(TAG_CURRENT, {"pi": KEY_INDEXED})},
        layer_listing=_listing(
            layers=(_layer(KEY_CURRENT), _layer(KEY_INDEXED), _layer(KEY_REMOVED))
        ),
    )
    plan = plan_prune(inputs)
    assert [layer.key for layer in plan.layers] == [KEY_REMOVED]
    assert plan.layers[0].files == (
        Path(f"/cache/{KEY_REMOVED}.tar"),
        Path(f"/cache/{KEY_REMOVED}.json"),
    )
    assert plan.layers[0].size == 100


def test_plan_removes_layers_of_removed_images() -> None:
    inputs = _inputs(
        images=[ImageEntry(reference=TAG_REMOVED, size_bytes=10)],
        index={TAG_REMOVED: _entry(TAG_REMOVED, {"pi": KEY_INDEXED})},
        layer_listing=_listing(layers=(_layer(KEY_INDEXED),)),
    )
    plan = plan_prune(inputs)
    assert [layer.key for layer in plan.layers] == [KEY_INDEXED]


def test_plan_removes_layers_without_index_entry() -> None:
    inputs = _inputs(
        layer_listing=_listing(layers=(_layer(KEY_ORPHANED),)),
    )
    plan = plan_prune(inputs)
    assert [layer.key for layer in plan.layers] == [KEY_ORPHANED]


def test_plan_keeps_files_newer_than_grace_time() -> None:
    inputs = _inputs(
        current_keys=frozenset(),
        layer_listing=_listing(
            layers=(_layer(KEY_ORPHANED, mtime=NEW),),
            orphans=(
                OrphanFile(Path("/cache/orphan.tar"), 5, NEW),
                OrphanFile(Path("/cache/old.tar"), 5, OLD),
            ),
        ),
        blob_listing=_blob_listing(
            blobs=(_blob(OTHER_BLOB_HEX, mtime=NEW),),
            temporary=(TemporaryBlob(Path("/blobs/sha256/.tmp-x"), 2, OLD),),
        ),
    )
    plan = plan_prune(inputs)
    # The fresh layer, the fresh orphan, and the fresh blob stay; the
    # old orphan and the old temporary blob are removed.
    assert plan.layers == ()
    assert [orphan.path for orphan in plan.orphan_layers] == [Path("/cache/old.tar")]
    assert plan.blobs == ()
    assert [tmp.path for tmp in plan.temporary_blobs] == [Path("/blobs/sha256/.tmp-x")]


def test_plan_keeps_stored_base_blobs_and_removes_others() -> None:
    inputs = _inputs(
        stored_base=_stored_base(),
        blob_listing=_blob_listing(
            blobs=(
                _blob(MANIFEST_DIGEST.removeprefix("sha256:")),
                _blob(CONFIG_DIGEST.removeprefix("sha256:")),
                _blob(LAYER_DIGEST.removeprefix("sha256:")),
                _blob(OTHER_BLOB_HEX),
            ),
        ),
    )
    plan = plan_prune(inputs)
    assert [blob.digest for blob in plan.blobs] == [f"sha256:{OTHER_BLOB_HEX}"]


def test_plan_removes_all_blobs_except_new_ones_without_stored_base() -> None:
    inputs = _inputs(
        blob_listing=_blob_listing(
            blobs=(
                _blob(MANIFEST_DIGEST.removeprefix("sha256:")),
                _blob(OTHER_BLOB_HEX, mtime=NEW),
            ),
        ),
    )
    plan = plan_prune(inputs)
    assert [blob.digest for blob in plan.blobs] == [MANIFEST_DIGEST]


def test_plan_forgets_index_entries_of_missing_and_removed_tags() -> None:
    inputs = _inputs(
        images=[ImageEntry(reference=TAG_REMOVED, size_bytes=10)],
        index={
            TAG_REMOVED: _entry(TAG_REMOVED),
            "localhost/agent-circus:eeeeeeeeeeee": _entry(
                "localhost/agent-circus:eeeeeeeeeeee"
            ),
        },
    )
    plan = plan_prune(inputs)
    assert set(plan.forget_tags) == {
        TAG_REMOVED,
        "localhost/agent-circus:eeeeeeeeeeee",
    }


def test_plan_without_current_config_keeps_only_used_and_indexed() -> None:
    inputs = _inputs(
        images=[
            ImageEntry(reference=TAG_IN_USE, size_bytes=10),
            ImageEntry(reference=TAG_OLD, size_bytes=10),
        ],
        images_in_use=frozenset({TAG_IN_USE}),
        index={TAG_IN_USE: _entry(TAG_IN_USE, {"pi": KEY_INDEXED})},
        layer_listing=_listing(layers=(_layer(KEY_INDEXED), _layer(KEY_REMOVED))),
        blob_listing=_blob_listing(blobs=(_blob(OTHER_BLOB_HEX),)),
    )
    plan = plan_prune(inputs)
    assert [removal.reference for removal in plan.images] == [TAG_OLD]
    assert [layer.key for layer in plan.layers] == [KEY_REMOVED]
    assert [blob.digest for blob in plan.blobs] == [f"sha256:{OTHER_BLOB_HEX}"]


def test_plan_is_empty_when_nothing_is_outdated() -> None:
    inputs = _inputs(
        images=[
            ImageEntry(reference=TAG_IN_USE, size_bytes=10),
            ImageEntry(reference=TAG_CURRENT, size_bytes=10),
            ImageEntry(reference=FOREIGN_TAG, size_bytes=10),
        ],
        images_in_use=frozenset({TAG_IN_USE}),
        current_tag=TAG_CURRENT,
        current_keys=frozenset({KEY_CURRENT}),
        stored_base=_stored_base(),
        index={TAG_CURRENT: _entry(TAG_CURRENT, {"pi": KEY_CURRENT})},
        layer_listing=_listing(layers=(_layer(KEY_CURRENT),)),
        blob_listing=_blob_listing(
            blobs=(
                _blob(MANIFEST_DIGEST.removeprefix("sha256:")),
                _blob(CONFIG_DIGEST.removeprefix("sha256:")),
                _blob(LAYER_DIGEST.removeprefix("sha256:")),
            ),
        ),
    )
    plan = plan_prune(inputs)
    assert plan.images == ()
    assert plan.layers == ()
    assert plan.orphan_layers == ()
    assert plan.blobs == ()
    assert plan.temporary_blobs == ()
    assert plan.forget_tags == ()


def test_grace_is_one_hour() -> None:
    assert GRACE.total_seconds() == 3600
