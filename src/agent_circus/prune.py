"""The prune plan for images, harness layers, and base blobs.

Old composite images, harness layers, and base blobs stay on disk after
base updates, pin changes, and refreshes. Prune decides from a pure
plan what can go: images that no sandbox uses, layers that no kept
image or the current project needs, and blobs of old bases, with a
one-hour grace time for files that another process may still write.

The plan (:func:`plan_prune`) is pure: it takes plain inputs and
returns a :class:`PrunePlan` without msb calls and without file
deletion. The execution lives in :func:`run_prune` (Task 4), and the
CLI owns the output.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from agent_circus.base_image import StoredBase
from agent_circus.composite import agent_circus_image_kind
from agent_circus.composite_index import (
    CompositeEntry,
    forget_composites,
    load_composite_index,
)
from agent_circus.images import (
    ImageEntry,
    build_image_remove_args,
    is_legacy_agent_image,
)
from agent_circus.layers import LayerCache, LayerListing, OrphanFile
from agent_circus.msb import MsbInvoker
from agent_circus.oci.blobs import BlobEntry, BlobListing, TemporaryBlob

logger = logging.getLogger(__name__)

#: Files changed within this period before ``now`` are never removed.
#: This protects a pull or an install that runs at the same moment in
#: another process (pulls do not take a lock).
GRACE = timedelta(hours=1)


def format_size(size: int) -> str:
    """Format a byte count with binary units for the prune output.

    :param size: Size in bytes.
    :returns: ``"512 B"``, ``"12.0 KiB"``, ``"480.3 MiB"``, or
        ``"1.4 GiB"`` (``TiB`` above that).
    """
    value = float(size)
    unit = "B"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            break
        value /= 1024
    if unit == "B":
        return f"{int(value)} B"
    return f"{value:.1f} {unit}"


@dataclass(frozen=True)
class ImageRemoval:
    """One image that prune removes.

    :ivar reference: Full image reference.
    :ivar size_bytes: Size that msb reports, or ``None`` when unknown;
        images share layers in msb, so the size is approximate.
    """

    reference: str
    size_bytes: int | None


@dataclass(frozen=True)
class LayerRemoval:
    """One harness layer that prune removes.

    :ivar key: The full layer key.
    :ivar files: Paths of the tar, the record, and (when present) the
        log file.
    :ivar size: Total size of the files in bytes.
    """

    key: str
    files: tuple[Path, ...]
    size: int


@dataclass(frozen=True)
class PruneInputs:
    """Plain inputs of the prune decision.

    :ivar images: The msb image cache entries.
    :ivar images_in_use: References that a sandbox (running or stopped)
        uses, from ``msb list``.
    :ivar current_tag: Composite tag of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :ivar current_keys: Layer keys of the current workspace, or ``None``
        when the project configuration is unreadable.
    :ivar stored_base: The stored base, or ``None`` when no base is
        stored.
    :ivar index: The composite index entries by tag.
    :ivar layer_listing: Snapshot of the layer cache files.
    :ivar blob_listing: Snapshot of the blob cache files.
    :ivar now: The current time; the tests pass a fixed value.
    :ivar legacy: Also remove unused 2.x images.
    """

    images: Sequence[ImageEntry]
    images_in_use: frozenset[str]
    current_tag: str | None
    current_keys: frozenset[str] | None
    stored_base: StoredBase | None
    index: Mapping[str, CompositeEntry]
    layer_listing: LayerListing
    blob_listing: BlobListing
    now: datetime
    legacy: bool = False


@dataclass(frozen=True)
class PrunePlan:
    """What prune removes and what it keeps.

    :ivar images: Images to remove, in msb list order.
    :ivar images_kept_in_use: Images that a sandbox uses, for the output.
    :ivar layers: Harness layers to remove, sorted by key.
    :ivar orphan_layers: Orphan layer files to remove, sorted by path.
    :ivar blobs: Base blobs to remove, sorted by path.
    :ivar temporary_blobs: Leftover temporary blob files to remove,
        sorted by path.
    :ivar forget_tags: Composite index tags to forget, sorted.
    """

    images: tuple[ImageRemoval, ...]
    images_kept_in_use: tuple[str, ...]
    layers: tuple[LayerRemoval, ...]
    orphan_layers: tuple[OrphanFile, ...]
    blobs: tuple[BlobEntry, ...]
    temporary_blobs: tuple[TemporaryBlob, ...]
    forget_tags: tuple[str, ...]


@dataclass(frozen=True)
class PruneResult:
    """The outcome of a prune run.

    :ivar removed_images: References of the removed images.
    :ivar kept_images: References of the images that stayed, because a
        sandbox uses them or because the removal failed.
    :ivar removed_layer_keys: Keys of the removed harness layers.
    :ivar removed_orphan_paths: Paths of the removed orphan layer files.
    :ivar removed_blob_digests: Digests of the removed blobs.
    :ivar removed_temporary_paths: Paths of the removed temporary blob
        files.
    :ivar freed_images: Approximate freed size of the images in bytes.
    :ivar freed_layers: Freed size of the layers, orphans included, in
        bytes.
    :ivar freed_blobs: Freed size of the blobs, temporary files
        included, in bytes.
    :ivar forgotten_tags: Composite index tags that were forgotten.
    """

    removed_images: tuple[str, ...]
    kept_images: tuple[str, ...]
    removed_layer_keys: tuple[str, ...]
    removed_orphan_paths: tuple[Path, ...]
    removed_blob_digests: tuple[str, ...]
    removed_temporary_paths: tuple[Path, ...]
    freed_images: int
    freed_layers: int
    freed_blobs: int
    forgotten_tags: tuple[str, ...]

    @property
    def freed_total(self) -> int:
        """Return the total freed size; images only approximately."""
        return self.freed_images + self.freed_layers + self.freed_blobs


def image_label(reference: str, size_bytes: int | None) -> str:
    """Return an image reference for the prune output, with its size.

    :param reference: Full image reference.
    :param size_bytes: Size that msb reports, or ``None`` when unknown.
    :returns: ``<ref> (1.4 GiB)``, or just ``<ref>`` without a size.
    """
    if size_bytes is None:
        return reference
    return f"{reference} ({format_size(size_bytes)})"


def _remove_file(path: Path) -> int:
    """Delete one cache file and return its size.

    A file that is already gone is fine. Another ``OSError`` only logs
    a warning; the file then does not count as freed.

    :param path: File to delete.
    :returns: The freed size in bytes, or ``0`` when the file stayed.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return 0
    except OSError as error:
        logger.warning("Cannot read the size of %s: %s", path, error)
        return 0
    try:
        path.unlink()
    except FileNotFoundError:
        return 0
    except OSError as error:
        logger.warning("Cannot remove %s: %s", path, error)
        return 0
    return size


def run_prune(
    invoker: MsbInvoker,
    plan: PrunePlan,
    *,
    layer_cache: LayerCache,
    index_path: Path,
    progress: Callable[[str], None] | None = None,
) -> PruneResult:
    """Execute a prune plan: remove images, layers, and blobs.

    Each image is removed with ``msb image remove`` (never forced). An
    image that msb keeps because a sandbox or snapshot uses it, and an
    image whose removal fails, both count as kept: their index entry
    stays and their layers are not removed. A file that is already gone
    is fine; another ``OSError`` only logs a warning and does not count
    as freed. The work folders of the layer cache are reset at the end.

    :param invoker: Invoker bound to the resolved msb binary.
    :param plan: The plan to execute (see :func:`plan_prune`).
    :param layer_cache: The layer cache; also provides the work folders.
    :param index_path: Path of the composite index file.
    :param progress: Called with finished lines of simple English.
    :returns: What was removed and kept, and the freed sizes.
    """

    def report(line: str) -> None:
        if progress is not None:
            progress(line)

    for reference in plan.images_kept_in_use:
        report(f"Kept image {reference}: a sandbox or snapshot uses it.")

    index = load_composite_index(index_path)
    removed_images: list[str] = []
    failed_images: list[str] = []
    for removal in plan.images:
        result = invoker.run(build_image_remove_args(removal.reference), check=False)
        if result.returncode == 0:
            report(
                f"Removed image {image_label(removal.reference, removal.size_bytes)}."
            )
            removed_images.append(removal.reference)
            continue
        stderr = result.stderr or ""
        if "in use" in stderr:
            report(f"Kept image {removal.reference}: a sandbox or snapshot uses it.")
        else:
            reason = stderr.strip().splitlines()[0] if stderr.strip() else "msb refused"
            report(f"Warning: could not remove image {removal.reference}: {reason}")
        failed_images.append(removal.reference)

    # Layers of images that stayed go back to "keep".
    restored_keys: set[str] = set()
    for reference in failed_images:
        entry = index.get(reference)
        if entry is not None:
            restored_keys.update(entry.layers.values())

    freed_layers = 0
    removed_layer_keys: list[str] = []
    for removal in plan.layers:
        if removal.key in restored_keys:
            continue
        for path in removal.files:
            freed_layers += _remove_file(path)
        removed_layer_keys.append(removal.key)
    removed_orphan_paths: list[Path] = []
    for orphan in plan.orphan_layers:
        freed_layers += _remove_file(orphan.path)
        removed_orphan_paths.append(orphan.path)

    freed_blobs = 0
    removed_blob_digests: list[str] = []
    for blob in plan.blobs:
        freed_blobs += _remove_file(blob.path)
        removed_blob_digests.append(blob.digest)
    removed_temporary_paths: list[Path] = []
    for item in plan.temporary_blobs:
        freed_blobs += _remove_file(item.path)
        removed_temporary_paths.append(item.path)

    layer_cache.reset_work_dirs()

    forgotten_tags = tuple(sorted(set(plan.forget_tags) - set(failed_images)))
    forget_composites(index_path, forgotten_tags)

    removed_set = set(removed_images)
    return PruneResult(
        removed_images=tuple(removed_images),
        kept_images=tuple(plan.images_kept_in_use + tuple(failed_images)),
        removed_layer_keys=tuple(removed_layer_keys),
        removed_orphan_paths=tuple(removed_orphan_paths),
        removed_blob_digests=tuple(removed_blob_digests),
        removed_temporary_paths=tuple(removed_temporary_paths),
        freed_images=sum(
            removal.size_bytes or 0
            for removal in plan.images
            if removal.reference in removed_set
        ),
        freed_layers=freed_layers,
        freed_blobs=freed_blobs,
        forgotten_tags=forgotten_tags,
    )


def plan_prune(inputs: PruneInputs) -> PrunePlan:
    """Compute what image prune removes, without touching anything.

    The plan keeps every image that a sandbox uses, the current
    composite tag, the base tag of the stored base, and every foreign
    tag; legacy 2.x tags only go with ``--legacy``. It keeps the layer
    keys of the current project and the layers of index entries whose
    tag stays in the msb cache, and the blobs of the stored base.
    Everything else goes, but any file changed within the grace time
    stays (see :data:`GRACE`). Index entries of tags that leave the msb
    cache are forgotten.

    :param inputs: The plain inputs of the decision.
    :returns: The plan of what to remove.
    """
    now_seconds = inputs.now.timestamp()
    cutoff = now_seconds - GRACE.total_seconds()

    def fresh(mtime: float) -> bool:
        """Return whether a file was changed within the grace time."""
        return mtime > cutoff

    keep_images = set(inputs.images_in_use)
    if inputs.current_tag is not None:
        keep_images.add(inputs.current_tag)
    if inputs.stored_base is not None:
        keep_images.add(inputs.stored_base.msb_tag)

    known_references = {entry.reference for entry in inputs.images}
    removals: list[ImageRemoval] = []
    kept_in_use: list[str] = []
    for entry in inputs.images:
        reference = entry.reference
        if reference in keep_images:
            if reference in inputs.images_in_use:
                kept_in_use.append(reference)
            continue
        if agent_circus_image_kind(reference) is None:
            # Foreign tags stay; legacy 2.x tags only go with --legacy.
            if inputs.legacy and is_legacy_agent_image(reference):
                removals.append(ImageRemoval(reference, entry.size_bytes))
            continue
        removals.append(ImageRemoval(reference, entry.size_bytes))

    removed_references = {removal.reference for removal in removals}
    staying_tags = known_references - removed_references

    kept_keys: set[str] = set(inputs.current_keys or ())
    for tag, entry in inputs.index.items():
        if tag in staying_tags:
            kept_keys.update(entry.layers.values())

    layers = tuple(
        LayerRemoval(
            key=layer.key,
            files=tuple(
                path
                for path in (layer.tar_path, layer.record_path, layer.log_path)
                if path is not None
            ),
            size=layer.size,
        )
        for layer in inputs.layer_listing.layers
        if layer.key not in kept_keys and not fresh(layer.mtime)
    )
    orphans = tuple(
        orphan for orphan in inputs.layer_listing.orphans if not fresh(orphan.mtime)
    )

    keep_blobs: set[str] = set()
    if inputs.stored_base is not None:
        image = inputs.stored_base.image
        keep_blobs = {
            image.manifest_digest,
            image.config_digest,
            *image.layer_digests,
        }
    blobs = tuple(
        blob
        for blob in inputs.blob_listing.blobs
        if blob.digest not in keep_blobs and not fresh(blob.mtime)
    )
    temporary_blobs = tuple(
        item for item in inputs.blob_listing.temporary if not fresh(item.mtime)
    )

    forget_tags = tuple(
        sorted(
            tag
            for tag in inputs.index
            if tag not in known_references or tag in removed_references
        )
    )

    return PrunePlan(
        images=tuple(removals),
        images_kept_in_use=tuple(kept_in_use),
        layers=layers,
        orphan_layers=orphans,
        blobs=blobs,
        temporary_blobs=temporary_blobs,
        forget_tags=forget_tags,
    )
