"""The harness layer key and the layer cache.

A harness layer is a tar file with the installed files of one harness.
It is built once in the installer sandbox and reused while its input
stays the same. The layer key is a SHA-256 over the definition files,
the effective versions, the image-api major of the base, and the
architecture, so a change in any of them produces a new layer.

The cache folder holds one tar, one record JSON file, and one install
log per layer. A layer counts only when the tar and the record file
exist; the record file is written last, so a crash in between leaves no
half layer in the cache.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_circus.config import AgentCircusConfig
from agent_circus.exceptions import HarnessError, HarnessInstallError
from agent_circus.harness import HarnessSource
from agent_circus.oci.compose import layer_diff_id

logger = logging.getLogger(__name__)

#: Version of the layer key and record format. Raise it when the guest
#: script changes what goes into a layer.
LAYER_FORMAT = 1

#: Accepted layer key form: 64 lower-case hex characters.
_KEY_PATTERN = re.compile(r"[0-9a-f]{64}")

#: Fields of a layer record with their accepted types.
_RECORD_FIELDS: dict[str, type | tuple[type, ...]] = {
    "key": str,
    "harness": str,
    "wanted_versions": dict,
    "installed_versions": dict,
    "diff_id": str,
    "size": int,
    "created": str,
    "seconds": (int, float),
    "image_api_major": int,
    "arch": str,
}


def layer_cache_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the default directory of the layer cache.

    ``$XDG_CACHE_HOME/agent-circus/layers`` when ``XDG_CACHE_HOME`` is
    absolute (the XDG spec says to ignore relative values), else
    ``$HOME/.cache/agent-circus/layers``.

    :param environ: Environment mapping read for ``XDG_CACHE_HOME`` and
        ``HOME``; defaults to :data:`os.environ` so tests can pass a dict.
    :returns: Cache directory path (not created).
    """
    env = os.environ if environ is None else environ
    cache_home = env.get("XDG_CACHE_HOME")
    if cache_home and Path(cache_home).is_absolute():
        base = Path(cache_home)
    else:
        base = Path(env.get("HOME", str(Path.home()))) / ".cache"
    return base / "agent-circus" / "layers"


def _collect_files(folder: Path) -> list[list[Any]]:
    """Collect ``[relative path, sha256, executable]`` of every file.

    :param folder: Definition folder to walk.
    :returns: One entry per regular file, sorted by relative path.
    :raises HarnessError: When the folder holds anything but regular
        files and folders.
    """
    files: list[list[Any]] = []
    if folder.is_symlink():
        raise HarnessError(f"{folder}: the definition folder is a symbolic link")
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames.sort()
        for name in dirnames:
            path = Path(dirpath) / name
            if path.is_symlink():
                raise HarnessError(
                    f"{folder}: the folder holds the symbolic link {path}"
                )
        for name in filenames:
            path = Path(dirpath) / name
            relative = path.relative_to(folder).as_posix()
            if path.is_symlink():
                raise HarnessError(
                    f"{folder}: the folder holds the symbolic link {path}"
                )
            if not path.is_file():
                raise HarnessError(f"{folder}: {relative} is not a regular file")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            files.append([relative, digest, bool(path.stat().st_mode & 0o111)])
    files.sort(key=lambda entry: entry[0])
    return files


def compute_layer_key(
    folder: Path,
    harness: str,
    versions: Mapping[str, str],
    image_api_major: int,
    arch: str,
) -> str:
    """Compute the layer key of one harness definition.

    The key covers every file of the definition folder (path, content,
    executable bit), the harness name, the effective versions, the
    image-api major of the base, and the architecture.

    :param folder: Definition folder.
    :param harness: Harness name.
    :param versions: Effective versions, including the ``latest`` literal.
    :param image_api_major: Image-api major version of the base.
    :param arch: CPU architecture the layer is built for, ``amd64`` or
        ``arm64``.
    :returns: The 64-character hex layer key.
    :raises HarnessError: When the folder holds a symbolic link or a
        non-regular file.
    """
    doc = {
        "format": LAYER_FORMAT,
        "harness": harness,
        "files": _collect_files(folder),
        "versions": dict(sorted(versions.items())),
        "image_api_major": image_api_major,
        "arch": arch,
    }
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class LayerRecord:
    """One finished layer in the cache.

    :ivar key: The layer key (64 hex characters).
    :ivar harness: Harness name the layer was built for.
    :ivar wanted_versions: Effective versions the install was started
        with; a ``latest`` pin stays the literal word here.
    :ivar installed_versions: Versions the guest really installed.
    :ivar diff_id: ``sha256:<hex>`` of the uncompressed tar content.
    :ivar size: Size of the tar file in bytes.
    :ivar created: RFC 3339 time of the install finish, ``%Y-%m-%dT%H:%M:%SZ``.
    :ivar seconds: Install time of the harness, measured on the host.
    :ivar image_api_major: Image-api major of the base the layer was
        built on.
    :ivar arch: CPU architecture the layer was built for.
    """

    key: str
    harness: str
    wanted_versions: dict[str, str]
    installed_versions: dict[str, str]
    diff_id: str
    size: int
    created: str
    seconds: float
    image_api_major: int
    arch: str


@dataclass(frozen=True)
class CachedLayer:
    """One full layer in the cache root (its tar and record exist).

    :ivar key: The full 64-character layer key.
    :ivar tar_path: Path of ``<key>.tar``.
    :ivar record_path: Path of ``<key>.json``.
    :ivar log_path: Path of ``<key>.log``, or ``None`` when absent.
    :ivar size: Total size of the files in bytes.
    :ivar mtime: Newest mtime of the files (epoch seconds).
    """

    key: str
    tar_path: Path
    record_path: Path
    log_path: Path | None
    size: int
    mtime: float


@dataclass(frozen=True)
class OrphanFile:
    """One file in the cache root that no full layer owns.

    That is a ``.tar``, ``.json``, or ``.log`` file without the full
    pair, or a file whose name is not ``<key>.<suffix>`` with a valid
    key.

    :ivar path: Path of the file.
    :ivar size: Size of the file in bytes.
    :ivar mtime: Mtime of the file (epoch seconds).
    """

    path: Path
    size: int
    mtime: float


@dataclass(frozen=True)
class LayerListing:
    """Snapshot of the layer cache files.

    :ivar layers: The full layers, sorted by key.
    :ivar orphans: The orphan files, sorted by path.
    """

    layers: tuple[CachedLayer, ...]
    orphans: tuple[OrphanFile, ...]


_LAYER_SUFFIXES = (".tar", ".json", ".log")


def _split_layer_name(name: str) -> tuple[str, str, bool]:
    """Split a cache file name into key stem and suffix.

    :param name: File name in the cache root.
    :returns: ``(stem, suffix, known)``; ``known`` is ``False`` when the
        name does not end in a layer suffix.
    """
    for suffix in _LAYER_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)], suffix, True
    return name, "", False


class LayerCache:
    """The folder that holds the finished harness layers.

    File names use the full 64-character layer key: ``<key>.tar``,
    ``<key>.json`` (the record), and ``<key>.log`` (the install log).
    The ``.incoming`` folder receives the files that the installer
    sandbox wrote; the ``.staging`` folder holds the definition copies
    that it reads.
    """

    def __init__(self, root: Path) -> None:
        """Point the cache at a root folder.

        :param root: Cache folder, created lazily by the methods that
            need it.
        """
        self._root = root

    @property
    def root(self) -> Path:
        """Return the cache root folder."""
        return self._root

    @property
    def incoming_dir(self) -> Path:
        """Return the folder the installer sandbox writes into."""
        return self._root / ".incoming"

    @property
    def staging_dir(self) -> Path:
        """Return the folder that holds the definition copies."""
        return self._root / ".staging"

    def _check_key(self, key: str) -> None:
        """Raise when a layer key is malformed.

        :param key: Layer key to check.
        :raises ValueError: When the key is not 64 hex characters.
        """
        if not _KEY_PATTERN.fullmatch(key):
            raise ValueError(f"{key!r} is not a valid layer key")

    def tar_path(self, key: str) -> Path:
        """Return the path of the layer tar for a key.

        :param key: Layer key.
        :returns: Path of ``<key>.tar`` (not necessarily present).
        :raises ValueError: When the key is malformed.
        """
        self._check_key(key)
        return self._root / f"{key}.tar"

    def record_path(self, key: str) -> Path:
        """Return the path of the layer record for a key.

        :param key: Layer key.
        :returns: Path of ``<key>.json`` (not necessarily present).
        :raises ValueError: When the key is malformed.
        """
        self._check_key(key)
        return self._root / f"{key}.json"

    def log_path(self, key: str) -> Path:
        """Return the path of the install log for a key.

        :param key: Layer key.
        :returns: Path of ``<key>.log`` (not necessarily present).
        :raises ValueError: When the key is malformed.
        """
        self._check_key(key)
        return self._root / f"{key}.log"

    def get(self, key: str) -> LayerRecord | None:
        """Return the layer record when the layer is fully cached.

        A layer counts only when its tar and its record file exist and
        the record is valid. Anything else is only logged at debug
        level: the cache is a cache, so a broken entry is rebuilt, not
        reported.

        :param key: Layer key.
        :returns: The record, or ``None`` when the layer is not cached.
        :raises ValueError: When the key is malformed.
        """
        self._check_key(key)
        tar = self.tar_path(key)
        record_file = self.record_path(key)
        if not tar.is_file() or not record_file.is_file():
            logger.debug("Layer %s is not in the cache (tar or record missing)", key)
            return None
        try:
            document = json.loads(record_file.read_text())
        except (json.JSONDecodeError, OSError) as error:
            logger.debug("Layer record %s is not valid: %s", record_file, error)
            return None
        if not isinstance(document, dict):
            logger.debug("Layer record %s is not a JSON object", record_file)
            return None
        if document.get("format") != LAYER_FORMAT:
            logger.debug("Layer record %s has an unknown format", record_file)
            return None
        for name, expected in _RECORD_FIELDS.items():
            value = document.get(name)
            if isinstance(value, bool) or not isinstance(value, expected):
                logger.debug(
                    "Layer record %s holds a wrong type for %s", record_file, name
                )
                return None
        if document["key"] != key:
            logger.debug("Layer record %s names another key", record_file)
            return None
        return LayerRecord(
            key=document["key"],
            harness=document["harness"],
            wanted_versions=document["wanted_versions"],
            installed_versions=document["installed_versions"],
            diff_id=document["diff_id"],
            size=document["size"],
            created=document["created"],
            seconds=document["seconds"],
            image_api_major=document["image_api_major"],
            arch=document["arch"],
        )

    def entries(self) -> LayerListing:
        """List the layer files directly in the cache root.

        The listing only reports what is on disk; the caller decides
        what to keep or remove. The work folders (``.incoming`` and
        ``.staging``) and every subfolder are ignored. A group of files
        with a valid key counts as a full layer only when its tar and
        its record file exist; every other file is an orphan.

        :returns: The snapshot of the cache files.
        """
        if not self._root.is_dir():
            return LayerListing((), ())
        groups: dict[str, dict[str, Path]] = {}
        orphans: list[OrphanFile] = []
        for path in sorted(self._root.iterdir()):
            if not path.is_file():
                continue
            stem, suffix, known = _split_layer_name(path.name)
            if known and _KEY_PATTERN.fullmatch(stem):
                groups.setdefault(stem, {})[suffix] = path
                continue
            stat = path.stat()
            orphans.append(OrphanFile(path, stat.st_size, stat.st_mtime))
        layers: list[CachedLayer] = []
        for key, group in sorted(groups.items()):
            tar = group.get(".tar")
            record = group.get(".json")
            if tar is None or record is None:
                for path in sorted(group.values()):
                    stat = path.stat()
                    orphans.append(OrphanFile(path, stat.st_size, stat.st_mtime))
                continue
            log = group.get(".log")
            layers.append(
                CachedLayer(
                    key=key,
                    tar_path=tar,
                    record_path=record,
                    log_path=log,
                    size=sum(path.stat().st_size for path in group.values()),
                    mtime=max(path.stat().st_mtime for path in group.values()),
                )
            )
        return LayerListing(tuple(layers), tuple(orphans))

    def reset_work_dirs(self) -> None:
        """Remove and re-create ``.incoming`` and ``.staging``.

        The caller holds the installer lock, so no other agent-circus
        process reads or writes the work folders at this moment.
        """
        for folder in (self.incoming_dir, self.staging_dir):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)

    def accept(
        self,
        key: str,
        harness: str,
        wanted_versions: Mapping[str, str],
        image_api_major: int,
        arch: str,
        seconds: float,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> LayerRecord:
        """Move a finished layer from ``.incoming`` into the cache.

        The record file is written last, so a crash in between leaves no
        half layer: :meth:`get` answers ``None`` until ``<key>.json``
        exists.

        :param key: Layer key of the finished install.
        :param harness: Harness name.
        :param wanted_versions: Effective versions the install was
            started with.
        :param image_api_major: Image-api major of the base.
        :param arch: CPU architecture the layer was built for.
        :param seconds: Install time measured on the host.
        :param now: Time source for the ``created`` field.
        :returns: The written record.
        :raises HarnessInstallError: When the tar or the versions file
            is missing, or the installed versions do not match the
            wanted ones.
        :raises ValueError: When the key is malformed.
        """
        self._check_key(key)
        incoming_tar = self.incoming_dir / f"{key}.tar"
        incoming_versions = self.incoming_dir / f"{key}.versions.json"
        incoming_log = self.incoming_dir / f"{key}.log"
        if not incoming_tar.is_file():
            raise HarnessInstallError(f"{incoming_tar} is missing.")
        if not incoming_versions.is_file():
            raise HarnessInstallError(f"{incoming_versions} is missing.")
        try:
            installed = json.loads(incoming_versions.read_text())
        except (json.JSONDecodeError, OSError) as error:
            raise HarnessInstallError(
                f"{incoming_versions} is not valid JSON: {error}"
            ) from error
        if not isinstance(installed, dict):
            raise HarnessInstallError(f"{incoming_versions} must be a JSON object.")
        wanted = dict(wanted_versions)
        missing = sorted(set(wanted) - set(installed))
        extra = sorted(set(installed) - set(wanted))
        if missing or extra:
            parts: list[str] = []
            if missing:
                parts.append(f"missing keys: {', '.join(missing)}")
            if extra:
                parts.append(f"extra keys: {', '.join(extra)}")
            raise HarnessInstallError(
                f"The versions file of harness {harness} does not match the "
                f"wanted versions ({'; '.join(parts)})."
            )
        for name, value in installed.items():
            if not isinstance(value, str) or not value:
                raise HarnessInstallError(
                    f"The versions file of harness {harness} holds the value "
                    f"{value!r} for {name}; every value must be a non-empty "
                    "string."
                )
        diff_id = layer_diff_id(incoming_tar)
        size = incoming_tar.stat().st_size
        self._root.mkdir(parents=True, exist_ok=True)
        os.replace(incoming_tar, self.tar_path(key))
        if incoming_log.is_file():
            os.replace(incoming_log, self.log_path(key))
        record = LayerRecord(
            key=key,
            harness=harness,
            wanted_versions=wanted,
            installed_versions=installed,
            diff_id=diff_id,
            size=size,
            created=now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            seconds=seconds,
            image_api_major=image_api_major,
            arch=arch,
        )
        document = {
            "format": LAYER_FORMAT,
            **{name: getattr(record, name) for name in _RECORD_FIELDS},
        }
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self._root, prefix=".tmp-", delete=False
            ) as tmp:
                tmp_name = tmp.name
                json.dump(document, tmp, indent=2, sort_keys=True)
                tmp.write("\n")
            os.replace(tmp_name, self.record_path(key))
        except OSError as error:
            if tmp_name is not None:
                Path(tmp_name).unlink(missing_ok=True)
            raise HarnessInstallError(
                f"Cannot write the layer record {self.record_path(key)}: {error}"
            ) from error
        incoming_versions.unlink(missing_ok=True)
        logger.debug("Accepted layer %s of harness %s into the cache", key, harness)
        return record


@dataclass(frozen=True)
class HarnessStatus:
    """The install state of one harness for ``harness list``.

    :ivar name: Harness name.
    :ivar source: Location of the definition, or ``None`` when the
        definition does not load.
    :ivar enabled: Whether the harness is in ``harnesses.enabled``.
    :ivar versions: Effective versions; empty when the definition does
        not load.
    :ivar key: Layer key, or ``None`` when unknown (no stored base, or
        a broken definition).
    :ivar record: The cached layer, or ``None`` when it is not cached.
    :ivar error: Definition load or key error, else ``None``.
    """

    name: str
    source: HarnessSource | None
    enabled: bool
    versions: dict[str, str]
    key: str | None
    record: LayerRecord | None
    error: str | None


def harness_statuses(
    config: AgentCircusConfig,
    workspace: Path,
    cache: LayerCache,
    base: tuple[int, str] | None,
    environ: Mapping[str, str] | None = None,
) -> list[HarnessStatus]:
    """Collect the install state of every known harness.

    The rows cover all definitions in the three locations plus every
    enabled name. A broken definition does not fail the run: its row
    carries the error instead. This function never uses the network and
    never runs msb.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param cache: The layer cache.
    :param base: ``(image_api_major, arch)`` of the stored base, or
        ``None`` when no base is stored; keys are only computed when the
        base is known.
    :param environ: Environment mapping for the config lookup.
    :returns: One status per harness, sorted by name.
    """
    from agent_circus.harness import available_harness_names, find_harness

    names = set(available_harness_names(workspace, environ))
    names.update(config.harnesses.enabled)
    statuses: list[HarnessStatus] = []
    for name in sorted(names):
        try:
            definition = find_harness(name, workspace, environ)
        except HarnessError as error:
            statuses.append(
                HarnessStatus(
                    name=name,
                    source=None,
                    enabled=name in config.harnesses.enabled,
                    versions={},
                    key=None,
                    record=None,
                    error=str(error),
                )
            )
            continue
        versions = dict(definition.versions)
        pins = config.harnesses.pins.get(name, {})
        error: str | None = None
        for pin_key in pins:
            if pin_key not in versions:
                error = (
                    f"harnesses.{name}.versions.{pin_key} is not a version key "
                    f"of {name}"
                )
        versions.update(pins)
        key: str | None = None
        record: LayerRecord | None = None
        if base is not None and error is None:
            image_api_major, arch = base
            try:
                key = compute_layer_key(
                    definition.path, name, versions, image_api_major, arch
                )
                record = cache.get(key)
            except HarnessError as key_error:
                error = str(key_error)
                key = None
        statuses.append(
            HarnessStatus(
                name=name,
                source=definition.source,
                enabled=name in config.harnesses.enabled,
                versions=versions,
                key=key,
                record=record,
                error=error,
            )
        )
    return statuses
