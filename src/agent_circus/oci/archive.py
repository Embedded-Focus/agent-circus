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

logger = logging.getLogger(__name__)

_CHUNK = 1 << 20


@dataclass(frozen=True)
class ArchiveLayer:
    """One layer file of a docker-archive.

    :ivar source: File on disk that holds the layer tar (a blob or a
        locally built layer).
    :ivar name: Member name of the layer in the archive, ``<hex>.tar``.
    """

    source: Path
    name: str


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


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    tar.addfile(_member_info(name, len(data)), io.BytesIO(data))


def _layer_name(path: Path) -> str:
    """Return the archive member name for a layer file: its content hash."""
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            hasher.update(chunk)
    return f"{hasher.hexdigest()}.tar"


def write_docker_archive(
    out: Path,
    config: dict[str, Any],
    layers: Sequence[Path],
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
    :param layers: Layer files on disk, in order; the member name of a
        layer is the SHA-256 of its stored bytes plus ``.tar``.
    :param tag: The single repository tag for ``manifest.json``.
    :raises OciError: When the archive cannot be written; the output
        file and any partial file are removed in that case.
    """
    config_bytes = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    config_name = f"{hashlib.sha256(config_bytes).hexdigest()}.json"
    partial = out.with_suffix(".partial")
    try:
        layer_names = [_layer_name(path) for path in layers]
        manifest_bytes = json.dumps(
            [{"Config": config_name, "RepoTags": [tag], "Layers": layer_names}],
            separators=(",", ":"),
        ).encode()
        with tarfile.open(partial, "w") as tar:
            _add_bytes(tar, config_name, config_bytes)
            _add_bytes(tar, "manifest.json", manifest_bytes)
            written: set[str] = set()
            for name, path in zip(layer_names, layers):
                if name in written:
                    continue
                written.add(name)
                with path.open("rb") as stream:
                    tar.addfile(_member_info(name, path.stat().st_size), stream)
        os.replace(partial, out)
    except Exception as error:
        partial.unlink(missing_ok=True)
        raise OciError(f"Cannot write the docker archive {out}: {error}") from error
    logger.debug("Wrote docker archive %s with %d layers", out, len(layer_names))


def _check_member_name(name: str, path: Path) -> None:
    """Reject member names that could escape the working directory.

    :param name: Member name from a manifest.
    :param path: Archive path, used in the error message.
    :raises OciError: When the name is absolute, contains ``/``, or is
        ``..``.
    """
    if "/" in name or name == "..":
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

    The manifest and the config are read in place. Each layer member is
    copied to ``workdir/<member name>`` in chunks; the archive is never
    extracted as a whole, and member names that contain ``/`` or ``..``
    are rejected.

    :param path: Archive file to read.
    :param workdir: Directory that receives the layer files (created when
        missing).
    :returns: The parsed archive content.
    :raises OciError: When ``manifest.json`` is missing or malformed,
        the manifest does not hold exactly one image, a member is
        missing, a member name is unsafe, or the archive is unreadable.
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
            tags = entry.get("RepoTags") or []
            layer_names = entry.get("Layers") or []
            if not isinstance(layer_names, list) or not all(
                isinstance(name, str) for name in layer_names
            ):
                raise OciError(f"Unexpected manifest in docker archive {path}.")
            layers: list[ArchiveLayer] = []
            for name in layer_names:
                _check_member_name(name, path)
                destination = workdir / name
                with (
                    _open_member(tar, name, path) as source,
                    destination.open("wb") as out,
                ):
                    shutil.copyfileobj(source, out, _CHUNK)
                layers.append(ArchiveLayer(source=destination, name=name))
    except tarfile.TarError as error:
        raise OciError(f"Cannot read the docker archive {path}: {error}") from error
    return DockerArchive(
        config=config,
        layers=tuple(layers),
        repo_tags=tuple(str(tag) for tag in tags),
    )
