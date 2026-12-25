"""Tests for the content-addressed blob cache."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci.blobs import BlobCache, default_blob_cache_dir

HEX64 = "ab" * 32
DIGEST = f"sha256:{HEX64}"


def test_default_blob_cache_dir_uses_absolute_xdg_cache_home() -> None:
    environ = {"XDG_CACHE_HOME": "/xdg/cache", "HOME": "/home/u"}
    assert default_blob_cache_dir(environ) == Path("/xdg/cache/agent-circus/oci/blobs")


def test_default_blob_cache_dir_ignores_relative_xdg_cache_home() -> None:
    environ = {"XDG_CACHE_HOME": "relative/cache", "HOME": "/home/u"}
    assert default_blob_cache_dir(environ) == Path(
        "/home/u/.cache/agent-circus/oci/blobs"
    )


def test_default_blob_cache_dir_falls_back_to_home() -> None:
    environ = {"HOME": "/home/u"}
    assert default_blob_cache_dir(environ) == Path(
        "/home/u/.cache/agent-circus/oci/blobs"
    )


def test_add_stream_stores_verified_blob(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path)
    content = b"layer-bytes"
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    path = cache.add_stream(digest, io.BytesIO(content))
    assert path == cache.path(digest)
    assert path.read_bytes() == content
    assert cache.has(digest)


def test_add_stream_rejects_digest_mismatch_and_leaves_no_file(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path)
    with pytest.raises(OciError, match="Digest mismatch"):
        cache.add_stream(DIGEST, io.BytesIO(b"other-bytes"))
    sha256_dir = tmp_path / "sha256"
    assert sha256_dir.exists()
    assert list(sha256_dir.iterdir()) == []


def test_add_stream_keeps_existing_blob(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path)
    content = b"layer-bytes"
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    first = cache.add_stream(digest, io.BytesIO(content))
    stamp = os.stat(first).st_ino
    second = cache.add_stream(digest, io.BytesIO(content))
    assert second == first
    # The existing file stays in place; the stream was only verified.
    assert os.stat(second).st_ino == stamp
    assert second.read_bytes() == content


def test_path_rejects_invalid_digest(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path)
    for digest in ("sha256:short", "sha256:" + "AB" * 32, "notadigest", ""):
        with pytest.raises(OciError, match="Invalid blob digest"):
            cache.path(digest)


def test_add_file_returns_sha256_digest(tmp_path: Path) -> None:
    cache = BlobCache(tmp_path)
    content = b"local-layer"
    source = tmp_path / "layer.tar"
    source.write_bytes(content)
    digest = cache.add_file(source)
    assert digest == f"sha256:{hashlib.sha256(content).hexdigest()}"
    assert cache.has(digest)
    assert cache.path(digest).read_bytes() == content


def test_blob_cache_entries_lists_blobs_and_temporary_files(tmp_path: Path) -> None:
    import os

    from agent_circus.oci.blobs import BlobListing

    cache = BlobCache(tmp_path / "cache")
    folder = tmp_path / "cache" / "sha256"
    folder.mkdir(parents=True)
    digest = "a" * 64
    (folder / digest).write_bytes(b"b" * 5)
    (folder / ".tmp-download").write_bytes(b"t" * 3)
    (folder / "junk").write_bytes(b"j")
    new = 2_000_000.0
    os.utime(folder / digest, (new, new))

    listing = cache.entries()

    assert isinstance(listing, BlobListing)
    assert [(blob.digest, blob.path) for blob in listing.blobs] == [
        (f"sha256:{digest}", folder / digest)
    ]
    assert listing.blobs[0].size == 5
    assert listing.blobs[0].mtime == new
    assert [tmp.path for tmp in listing.temporary] == [folder / ".tmp-download"]
    assert listing.temporary[0].size == 3
    assert listing.temporary[0].mtime == (folder / ".tmp-download").stat().st_mtime


def test_blob_cache_entries_answers_empty_without_cache_folder(tmp_path: Path) -> None:
    from agent_circus.oci.blobs import BlobListing

    listing = BlobCache(tmp_path / "cache").entries()
    assert isinstance(listing, BlobListing)
    assert listing.blobs == ()
    assert listing.temporary == ()
