"""Content-addressed cache for image blobs (configs and layers)."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent_circus.exceptions import OciError
from agent_circus.oci.reference import DIGEST_PATTERN

logger = logging.getLogger(__name__)

_CHUNK = 1 << 20

#: Accepted blob file name: 64 lower-case hex characters.
_BLOB_NAME_PATTERN = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class BlobEntry:
    """One blob file in the cache.

    :ivar digest: ``sha256:<hex>`` digest of the blob.
    :ivar path: Path of the blob file.
    :ivar size: Size of the file in bytes.
    :ivar mtime: Mtime of the file (epoch seconds).
    """

    digest: str
    path: Path
    size: int
    mtime: float


@dataclass(frozen=True)
class TemporaryBlob:
    """One leftover ``.tmp-`` file in the blob folder.

    :ivar path: Path of the file.
    :ivar size: Size of the file in bytes.
    :ivar mtime: Mtime of the file (epoch seconds).
    """

    path: Path
    size: int
    mtime: float


@dataclass(frozen=True)
class BlobListing:
    """Snapshot of the blob cache files.

    :ivar blobs: The blob files, sorted by path.
    :ivar temporary: The ``.tmp-`` files, sorted by path.
    """

    blobs: tuple[BlobEntry, ...]
    temporary: tuple[TemporaryBlob, ...]


class ByteStream(Protocol):
    """A readable binary stream, such as an open file or an HTTP response."""

    def read(self, size: int = -1, /) -> bytes:
        """Read up to ``size`` bytes; ``-1`` reads to the end."""
        ...


def default_blob_cache_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the default directory of the blob cache.

    ``$XDG_CACHE_HOME/agent-circus/oci/blobs`` when ``XDG_CACHE_HOME``
    is absolute (the XDG spec says to ignore relative values), else
    ``$HOME/.cache/agent-circus/oci/blobs``.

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
    return base / "agent-circus" / "oci" / "blobs"


class BlobCache:
    """A store of blobs under ``root/sha256/<hex>``, named by their digest.

    A file only appears under its final name after the SHA-256 of the
    stored bytes matched the digest, so a corrupt download never counts
    as cached.
    """

    def __init__(self, root: Path) -> None:
        """Create the cache view for one root directory.

        :param root: Directory that holds the ``sha256`` subfolder.
        """
        self._root = root

    def path(self, digest: str) -> Path:
        """Return the file path for one blob digest.

        :param digest: ``sha256:...`` digest of the blob.
        :returns: Path ``root/sha256/<hex>`` (not necessarily present).
        :raises OciError: When the digest is malformed.
        """
        match = DIGEST_PATTERN.fullmatch(digest)
        if not match:
            raise OciError(f"Invalid blob digest {digest!r}: expected sha256:<64 hex>")
        return self._root / "sha256" / digest.removeprefix("sha256:")

    def entries(self) -> BlobListing:
        """List the files in the blob folder.

        The listing only reports what is on disk; the caller decides
        what to keep or remove. Files that are neither a blob name (64
        lower-case hex characters) nor a ``.tmp-`` file are ignored.

        :returns: The snapshot of the blob files.
        """
        folder = self._root / "sha256"
        if not folder.is_dir():
            return BlobListing((), ())
        blobs: list[BlobEntry] = []
        temporary: list[TemporaryBlob] = []
        for path in sorted(folder.iterdir()):
            if not path.is_file():
                continue
            stat = path.stat()
            if path.name.startswith(".tmp-"):
                temporary.append(TemporaryBlob(path, stat.st_size, stat.st_mtime))
            elif _BLOB_NAME_PATTERN.fullmatch(path.name):
                blobs.append(
                    BlobEntry(
                        digest=f"sha256:{path.name}",
                        path=path,
                        size=stat.st_size,
                        mtime=stat.st_mtime,
                    )
                )
        return BlobListing(tuple(blobs), tuple(temporary))

    def has(self, digest: str) -> bool:
        """Return whether the blob is already in the cache.

        :param digest: ``sha256:...`` digest of the blob.
        :returns: ``True`` when the blob file exists.
        """
        return self.path(digest).is_file()

    def add_stream(self, digest: str, stream: ByteStream) -> Path:
        """Verify a stream against a digest and store it as a blob.

        The stream is read in chunks into a temporary file in the cache
        folder while its SHA-256 is computed. On a digest mismatch the
        temporary file is deleted and no blob file is written. When the
        blob already exists, the stream is still read to the end (so the
        caller can drain a connection) but the existing file is kept.

        :param digest: ``sha256:...`` digest the content must have.
        :param stream: Binary stream with the blob content.
        :returns: Final path of the blob in the cache.
        :raises OciError: When the digest is malformed or the content
            does not match it.
        """
        final = self.path(digest)
        folder = final.parent
        folder.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=folder, prefix=".tmp-", delete=False
            ) as tmp:
                tmp_name = tmp.name
                while chunk := stream.read(_CHUNK):
                    hasher.update(chunk)
                    tmp.write(chunk)
            if f"sha256:{hasher.hexdigest()}" != digest:
                raise OciError(
                    f"Digest mismatch for {digest}: got sha256:{hasher.hexdigest()}"
                )
        except BaseException:
            if tmp_name is not None:
                Path(tmp_name).unlink(missing_ok=True)
            raise
        if not final.exists():
            os.replace(tmp_name, final)
        else:
            logger.debug("Blob %s already cached, keeping the existing file", digest)
            Path(tmp_name).unlink()
        return final

    def add_file(self, path: Path) -> str:
        """Copy a local file into the cache under its content digest.

        :param path: File to hash and copy, for example a locally built
            layer tar.
        :returns: ``sha256:...`` digest of the file content.
        :raises OciError: When the file cannot be read.
        """
        with path.open("rb") as stream:
            hasher = hashlib.sha256()
            while chunk := stream.read(_CHUNK):
                hasher.update(chunk)
        digest = f"sha256:{hasher.hexdigest()}"
        with path.open("rb") as stream:
            self.add_stream(digest, stream)
        return digest
