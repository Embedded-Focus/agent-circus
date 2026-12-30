"""Index of the composite images in the msb image cache.

Prune must know which harness layers the composite images in the msb
cache were made of, but msb does not show image labels. The image
preparation therefore records one entry per composite tag in a small
index file next to the base state. The index is a cache, like the base
state: a lost or broken file costs only that prune keeps layers it
could have removed, and the next ``up`` or ``build`` fills it again.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_circus.oci.state import default_state_folder

logger = logging.getLogger(__name__)

#: Version of the index file format.
INDEX_VERSION = 1


@dataclass(frozen=True)
class CompositeEntry:
    """One composite image in the index.

    :ivar tag: The composite tag, ``localhost/agent-circus:<hash12>``.
    :ivar base_manifest_digest: Manifest digest of the base the image
        was composed from.
    :ivar layers: Harness name -> full layer key of each harness layer
        in the image.
    :ivar recorded_at: RFC 3339 time of the record,
        ``%Y-%m-%dT%H:%M:%SZ``.
    """

    tag: str
    base_manifest_digest: str
    layers: dict[str, str]
    recorded_at: str


def default_composite_index_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the default path of the composite index file.

    ``$XDG_STATE_HOME/agent-circus/composites.json`` when
    ``XDG_STATE_HOME`` is absolute (the XDG spec says to ignore relative
    values), else ``$HOME/.local/state/agent-circus/composites.json``.

    :param environ: Environment mapping read for ``XDG_STATE_HOME`` and
        ``HOME``; defaults to :data:`os.environ` so tests can pass a dict.
    :returns: Index file path (not created).
    """
    return default_state_folder(environ) / "composites.json"


def _entries_from_document(document: object, path: Path) -> dict[str, CompositeEntry]:
    """Parse the composite entries of an index document.

    A wrong document shape answers an empty index; a single broken
    entry is skipped and the others load.

    :param document: Parsed JSON document.
    :param path: Index file path, for the log messages.
    :returns: The valid entries by tag.
    """
    if not isinstance(document, dict) or document.get("version") != INDEX_VERSION:
        logger.debug("Composite index %s has an unknown format", path)
        return {}
    composites = document.get("composites")
    if not isinstance(composites, dict):
        logger.debug("Composite index %s holds no composites object", path)
        return {}
    entries: dict[str, CompositeEntry] = {}
    for tag, raw in composites.items():
        if not isinstance(tag, str) or not isinstance(raw, dict):
            logger.debug("Composite index %s holds a broken entry: %r", path, tag)
            continue
        base = raw.get("base")
        layers = raw.get("layers")
        recorded_at = raw.get("recorded_at")
        if (
            not isinstance(base, str)
            or not base
            or not isinstance(layers, dict)
            or not all(
                isinstance(name, str) and isinstance(key, str)
                for name, key in layers.items()
            )
            or not isinstance(recorded_at, str)
            or not recorded_at
        ):
            logger.debug("Composite index %s holds a broken entry for %s", path, tag)
            continue
        entries[tag] = CompositeEntry(
            tag=tag,
            base_manifest_digest=base,
            layers=dict(layers),
            recorded_at=recorded_at,
        )
    return entries


def load_composite_index(path: Path) -> dict[str, CompositeEntry]:
    """Read the composite index file.

    The index is a cache, so every problem is only logged at debug
    level and answered with an empty (or partial) index.

    :param path: Index file path.
    :returns: The valid entries by tag; ``{}`` for a missing or broken
        file.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        logger.debug("No composite index at %s: %s", path, error)
        return {}
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        logger.debug("Composite index %s is not valid JSON: %s", path, error)
        return {}
    return _entries_from_document(document, path)


def _write_index(path: Path, entries: dict[str, CompositeEntry]) -> None:
    """Write the index file atomically.

    The file is written to a temporary file in the same folder and then
    renamed, so a reader never sees a half-written file.

    :param path: Index file path.
    :param entries: Entries to store.
    """
    document = {
        "version": INDEX_VERSION,
        "composites": {
            entry.tag: {
                "base": entry.base_manifest_digest,
                "layers": entry.layers,
                "recorded_at": entry.recorded_at,
            }
            for entry in entries.values()
        },
    }
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=".tmp-", delete=False
        ) as tmp:
            tmp_name = tmp.name
            json.dump(document, tmp, indent=2)
            tmp.write("\n")
        os.replace(tmp_name, path)
    except OSError as error:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        logger.warning("Cannot write the composite index %s: %s", path, error)


def record_composite(path: Path, entry: CompositeEntry) -> None:
    """Add or replace one entry in the composite index.

    A broken existing file is replaced with an index that holds only
    the new entry. The image preparation never fails because of the
    index: an ``OSError`` only logs a warning.

    :param path: Index file path.
    :param entry: Entry to store.
    """
    entries = load_composite_index(path)
    entries[entry.tag] = entry
    _write_index(path, entries)


def forget_composites(path: Path, tags: Collection[str]) -> None:
    """Remove the entries for the given tags from the composite index.

    Nothing is written when no entry changes.

    :param path: Index file path.
    :param tags: Tags to forget; unknown tags are ignored.
    """
    entries = load_composite_index(path)
    dropped = set(tags)
    remaining = {tag: entry for tag, entry in entries.items() if tag not in dropped}
    if len(remaining) == len(entries):
        return
    _write_index(path, remaining)
