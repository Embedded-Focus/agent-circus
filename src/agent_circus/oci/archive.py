"""Reading and writing of docker-archive tar files."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import tarfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_circus.exceptions import OciError
from agent_circus.oci.reference import DIGEST_PATTERN

logger = logging.getLogger(__name__)

_CHUNK = 1 << 20


@dataclass(frozen=True)
class ArchiveLayer:
    """One layer file of a docker-archive.

    :ivar source: File on disk that holds the layer tar (a blob or a
        locally built layer).
    :ivar name: File name of the layer in the working directory, for
        example ``000_blobs_sha256_<hex>``.
    """

    source: Path
    name: str


@dataclass(frozen=True)
class KnownLayer:
    """A layer file whose SHA-256 digest is already known.

    :ivar path: Layer file on disk.
    :ivar digest: ``sha256:<hex>`` of the file bytes as stored.
    """

    path: Path
    digest: str


@dataclass(frozen=True)
class DockerArchive:
    """Content of a docker-archive file.

    :ivar config: Parsed image config JSON.
    :ivar layers: Layer files, in manifest order.
    :ivar repo_tags: Repository tags recorded in the manifest.
    """

    config: dict[str, Any]
    layers: tuple[ArchiveLayer, ...]
    repo_tags: tuple[str, ...]


def _member_info(name: str, size: int) -> tarfile.TarInfo:
    """Build a TarInfo with the fixed metadata of a deterministic archive."""
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = 0
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _flat_name(name: str) -> str:
    """Flatten a member name for the working directory.

    :param name: Member name from a manifest, for example
        ``blobs/sha256/<hex>``.
    :returns: The name with ``/`` replaced by ``_``.
    """
    return name.replace("/", "_")


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    tar.addfile(_member_info(name, len(data)), io.BytesIO(data))


def _layer_name(path: Path) -> str:
    """Return the archive member name for a layer file: its content hash."""
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            hasher.update(chunk)
    return f"{hasher.hexdigest()}.tar"


def _entry_name(entry: Path | KnownLayer) -> str:
    """Return the archive member name for one layer entry.

    :param entry: A plain layer file (hashed now), or a layer whose
        digest is already known (used as is).
    :returns: The member name, ``<hex>.tar``.
    :raises OciError: When the digest of a :class:`KnownLayer` is not a
        valid ``sha256:`` digest.
    """
    if isinstance(entry, KnownLayer):
        if not DIGEST_PATTERN.fullmatch(entry.digest):
            raise OciError(f"{entry.digest!r} is not a valid sha256 digest")
        return f"{entry.digest.removeprefix('sha256:')}.tar"
    return _layer_name(entry)


def write_docker_archive(
    out: Path,
    config: dict[str, Any],
    layers: Sequence[Path | KnownLayer],
    tag: str,
) -> None:
    """Write a docker-archive that ``msb load`` accepts.

    The archive holds the config JSON, ``manifest.json``, and one member
    per layer, in this order. A layer that appears twice in ``layers``
    is written once. Every member gets fixed metadata (mtime 0, uid/gid
    0, mode 0o644), so the same input gives the same bytes.

    :param out: Path of the archive to write.
    :param config: Image config JSON; the config member is named after
        the SHA-256 of its serialized bytes.
    :param layers: Layer entries on disk, in order; the member name of a
        layer is the SHA-256 of its stored bytes plus ``.tar``. A
        :class:`KnownLayer` is not hashed; its member name comes from
        its ``digest``.
    :param tag: The single repository tag for ``manifest.json``.
    :raises OciError: When the archive cannot be written or the digest
        of a :class:`KnownLayer` is invalid; the output file and any
        partial file are removed in that case.
    """
    config_bytes = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    config_name = f"{hashlib.sha256(config_bytes).hexdigest()}.json"
    partial = out.with_name(out.name + ".partial")
    try:
        layer_names = [_entry_name(entry) for entry in layers]
        manifest_bytes = json.dumps(
            [{"Config": config_name, "RepoTags": [tag], "Layers": layer_names}],
            separators=(",", ":"),
        ).encode()
        with tarfile.open(partial, "w") as tar:
            _add_bytes(tar, config_name, config_bytes)
            _add_bytes(tar, "manifest.json", manifest_bytes)
            written: set[str] = set()
            for name, entry in zip(layer_names, layers):
                if name in written:
                    continue
                written.add(name)
                path = entry.path if isinstance(entry, KnownLayer) else entry
                with path.open("rb") as stream:
                    tar.addfile(_member_info(name, path.stat().st_size), stream)
        os.replace(partial, out)
    except Exception as error:
        partial.unlink(missing_ok=True)
        raise OciError(f"Cannot write the docker archive {out}: {error}") from error
    logger.debug("Wrote docker archive %s with %d layers", out, len(layer_names))


def _check_member_name(name: str, path: Path) -> None:
    """Reject member names that could escape the working directory.

    A relative name with ``/`` is fine: Docker 25 lists layers as
    ``blobs/sha256/<hex>`` and older versions as ``<id>/layer.tar``.

    :param name: Member name from a manifest.
    :param path: Archive path, used in the error message.
    :raises OciError: When the name is absolute, contains a backslash,
        or has an empty, ``.``, or ``..`` part.
    """
    if name.startswith("/") or "\\" in name:
        raise OciError(f"Unsafe member name {name!r} in docker archive {path}")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise OciError(f"Unsafe member name {name!r} in docker archive {path}")


def _open_member(tar: tarfile.TarFile, name: str, path: Path) -> Any:
    """Return the extracted file object of one archive member.

    :param tar: Open archive.
    :param name: Member name.
    :param path: Archive path, used in error messages.
    :returns: A binary file object with the member content.
    :raises OciError: When the member is missing or not a regular file.
    """
    try:
        member = tar.getmember(name)
    except KeyError as error:
        raise OciError(
            f"Member {name!r} is missing from docker archive {path}"
        ) from error
    stream = tar.extractfile(member)
    if stream is None:
        raise OciError(
            f"Member {name!r} in docker archive {path} is not a regular file"
        )
    return stream


def read_docker_archive(path: Path, workdir: Path) -> DockerArchive:
    """Read a docker-archive written by ``docker save``, ``podman save``,
    or :func:`write_docker_archive`.

    The manifest and the config are read in place. Each distinct layer
    member is copied once to ``workdir`` under a unique flat name
    (``<index>_<member name with / replaced by _>``); the index counts
    distinct member names in manifest order, so members whose flat names
    collide (``a/b`` and ``a_b``) stay apart. A member that the manifest
    lists twice is copied once and both entries share the file. The
    archive is never extracted as a whole, and member names that could
    escape the working directory are rejected.

    :param path: Archive file to read.
    :param workdir: Directory that receives the layer files (created when
        missing).
    :returns: The parsed archive content.
    :raises OciError: When the archive is unreadable, ``manifest.json``
        is missing or malformed, the manifest does not hold exactly one
        image, the config is not a JSON object, a member is missing, or
        a member name is unsafe.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(path, "r:*") as tar:
            with _open_member(tar, "manifest.json", path) as stream:
                manifest_raw = stream.read()
            try:
                manifest = json.loads(manifest_raw)
            except json.JSONDecodeError as error:
                raise OciError(
                    f"Unexpected manifest in docker archive {path}."
                ) from error
            if (
                not isinstance(manifest, list)
                or len(manifest) != 1
                or not isinstance(manifest[0], dict)
            ):
                raise OciError(
                    f"Unexpected manifest in docker archive {path}: "
                    "expected exactly one image."
                )
            entry = manifest[0]
            config_name = entry.get("Config")
            if not isinstance(config_name, str) or not config_name:
                raise OciError(f"Unexpected manifest in docker archive {path}.")
            _check_member_name(config_name, path)
            with _open_member(tar, config_name, path) as stream:
                config_raw = stream.read()
            try:
                config = json.loads(config_raw)
            except json.JSONDecodeError as error:
                raise OciError(
                    f"Unexpected config in docker archive {path}."
                ) from error
            if not isinstance(config, dict):
                raise OciError(
                    f"Unexpected config in docker archive {path}: "
                    "expected a JSON object."
                )
            tags = entry.get("RepoTags") or []
            layer_names = entry.get("Layers") or []
            if not isinstance(layer_names, list) or not all(
                isinstance(name, str) for name in layer_names
            ):
                raise OciError(f"Unexpected manifest in docker archive {path}.")
            layers: list[ArchiveLayer] = []
            working: dict[str, Path] = {}
            for name in layer_names:
                _check_member_name(name, path)
                destination = working.get(name)
                if destination is None:
                    destination = workdir / f"{len(working):03d}_{_flat_name(name)}"
                    with (
                        _open_member(tar, name, path) as source,
                        destination.open("wb") as out,
                    ):
                        shutil.copyfileobj(source, out, _CHUNK)
                    working[name] = destination
                layers.append(ArchiveLayer(source=destination, name=destination.name))
    except (tarfile.TarError, OSError) as error:
        raise OciError(f"Cannot read the docker archive {path}: {error}") from error
    return DockerArchive(
        config=config,
        layers=tuple(layers),
        repo_tags=tuple(str(tag) for tag in tags),
    )
