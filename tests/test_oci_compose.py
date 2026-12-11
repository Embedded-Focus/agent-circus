"""Tests for image composition."""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import tarfile
from pathlib import Path
from typing import Any

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci import compose as compose_module
from agent_circus.oci.archive import KnownLayer, read_docker_archive
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.compose import (
    compose_config,
    layer_diff_id,
    write_composite_archive,
)
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import PulledImage

CREATED = "2026-12-06T00:00:00Z"


def _gzip_blob(tmp_path: Path, name: str, content: bytes) -> tuple[Path, str]:
    """Write a gzip layer blob; return its path and digest."""
    blob = tmp_path / name
    blob.write_bytes(gzip.compress(content))
    return blob, f"sha256:{hashlib.sha256(blob.read_bytes()).hexdigest()}"


def _plain_tar(tmp_path: Path, name: str, member: str, content: bytes) -> Path:
    """Write a small plain tar layer with one member."""
    path = tmp_path / name
    with tarfile.open(path, "w") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return path


def test_layer_diff_id_hashes_uncompressed_content(tmp_path: Path) -> None:
    content = b"tar-content"
    plain = _plain_tar(tmp_path, "plain.tar", "opt/file", content)
    gzipped = tmp_path / "plain.tar.gz"
    gzipped.write_bytes(gzip.compress(plain.read_bytes()))
    assert layer_diff_id(plain) == layer_diff_id(gzipped)
    assert layer_diff_id(plain) == (
        f"sha256:{hashlib.sha256(plain.read_bytes()).hexdigest()}"
    )


def test_layer_diff_id_reports_broken_layer_file(tmp_path: Path) -> None:
    truncated = tmp_path / "truncated.tar.gz"
    truncated.write_bytes(b"\x1f\x8b" + b"half-a-stream")
    with pytest.raises(OciError, match="truncated"):
        layer_diff_id(truncated)
    with pytest.raises(OciError, match="Cannot read the layer file"):
        layer_diff_id(tmp_path / "missing.tar")


BASE_CONFIG: dict[str, Any] = {
    "architecture": "amd64",
    "os": "linux",
    "created": "2020-01-01T00:00:00Z",
    "config": {"Labels": {"io.agent-circus.image-api": "0.9", "keep": "yes"}},
    "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "aa" * 32]},
    "history": [{"created": "2020-01-01T00:00:00Z", "created_by": "base"}],
}


def test_compose_config_appends_diff_ids_history_and_labels() -> None:
    result = compose_config(
        BASE_CONFIG,
        ["sha256:" + "bb" * 32, "sha256:" + "cc" * 32],
        labels={"io.agent-circus.image-api": "1.0.0", "new": "x"},
        created=CREATED,
        history_comments=["Add pi", "Add claude-code"],
    )
    assert result["rootfs"]["diff_ids"] == [
        "sha256:" + "aa" * 32,
        "sha256:" + "bb" * 32,
        "sha256:" + "cc" * 32,
    ]
    assert result["history"] == [
        {"created": "2020-01-01T00:00:00Z", "created_by": "base"},
        {"created": CREATED, "created_by": "agent-circus", "comment": "Add pi"},
        {
            "created": CREATED,
            "created_by": "agent-circus",
            "comment": "Add claude-code",
        },
    ]
    assert result["config"]["Labels"] == {
        "io.agent-circus.image-api": "1.0.0",
        "keep": "yes",
        "new": "x",
    }
    assert result["created"] == CREATED
    assert result["architecture"] == "amd64"


def test_compose_config_does_not_change_base_config() -> None:
    base = copy.deepcopy(BASE_CONFIG)
    compose_config(
        base,
        ["sha256:" + "bb" * 32],
        labels={"a": "b"},
        created=CREATED,
        history_comments=["Add pi"],
    )
    assert base == BASE_CONFIG


def test_compose_config_creates_missing_sections() -> None:
    result = compose_config(
        {"architecture": "amd64"},
        ["sha256:" + "bb" * 32],
        labels={"io.agent-circus.image-api": "1.0.0"},
        created=CREATED,
        history_comments=["Add pi"],
    )
    assert result["rootfs"] == {
        "type": "layers",
        "diff_ids": ["sha256:" + "bb" * 32],
    }
    assert result["config"]["Labels"] == {"io.agent-circus.image-api": "1.0.0"}
    assert result["history"] == [
        {"created": CREATED, "created_by": "agent-circus", "comment": "Add pi"}
    ]


def test_compose_config_rejects_mismatched_history_comments() -> None:
    with pytest.raises(ValueError, match="history"):
        compose_config(
            BASE_CONFIG,
            ["sha256:" + "bb" * 32, "sha256:" + "cc" * 32],
            labels={},
            created=CREATED,
            history_comments=["only-one"],
        )


def _pulled_image(tmp_path: Path, cache: BlobCache) -> tuple[PulledImage, str]:
    """Build a PulledImage by hand with its layer blob in the cache."""
    content = b"base-layer-content"
    blob, digest = _gzip_blob(tmp_path, "base-blob.tar.gz", content)
    cache.add_stream(digest, io.BytesIO(blob.read_bytes()))
    diff_id = f"sha256:{hashlib.sha256(content).hexdigest()}"
    config: dict[str, Any] = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": {}},
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        "history": [],
    }
    reference = parse_reference("ghcr.io/example/base:1")
    return (
        PulledImage(
            reference=reference,
            manifest_digest="sha256:" + "11" * 32,
            platform="linux/amd64",
            config_digest="sha256:" + "22" * 32,
            config=config,
            layer_digests=(digest,),
            layer_media_types=("application/vnd.oci.image.layer.v1.tar+gzip",),
        ),
        diff_id,
    )


def test_write_composite_archive_lists_base_and_extra_layers(
    tmp_path: Path,
) -> None:
    cache = BlobCache(tmp_path / "cache")
    base, base_diff_id = _pulled_image(tmp_path, cache)
    extra = _plain_tar(tmp_path, "extra.tar", "opt/demo", b"demo")
    out = tmp_path / "composite.tar"
    write_composite_archive(
        out,
        base,
        cache,
        [extra],
        tag="localhost/agent-circus:abc123",
        labels={"io.agent-circus.image-api": "1.0.0"},
        created=CREATED,
        history_comments=["Add demo harness"],
    )
    archive = read_docker_archive(out, tmp_path / "work")
    assert archive.repo_tags == ("localhost/agent-circus:abc123",)
    assert len(archive.layers) == 2
    diff_ids = archive.config["rootfs"]["diff_ids"]
    assert diff_ids == [
        base_diff_id,
        f"sha256:{hashlib.sha256(extra.read_bytes()).hexdigest()}",
    ]
    for layer, diff_id in zip(archive.layers, diff_ids):
        assert layer_diff_id(layer.source) == diff_id
    assert archive.config["config"]["Labels"] == {"io.agent-circus.image-api": "1.0.0"}
    assert archive.config["created"] == CREATED


def test_write_composite_archive_accepts_known_plain_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A KnownLayer with the correct diff_id gives the same archive as
    the Path form, and the tar is not hashed again."""
    cache = BlobCache(tmp_path / "cache")
    base, base_diff_id = _pulled_image(tmp_path, cache)
    extra = _plain_tar(tmp_path, "extra.tar", "opt/demo", b"demo")
    digest = f"sha256:{hashlib.sha256(extra.read_bytes()).hexdigest()}"
    out = tmp_path / "composite.tar"

    def fail(*args: object, **kwargs: object) -> str:
        pytest.fail("layer_diff_id was called for a KnownLayer")

    monkeypatch.setattr(compose_module, "layer_diff_id", fail)
    write_composite_archive(
        out,
        base,
        cache,
        [KnownLayer(extra, digest)],
        tag="localhost/agent-circus:abc123",
        labels={"io.agent-circus.image-api": "1.0.0"},
        created=CREATED,
        history_comments=["Add demo harness"],
    )
    archive = read_docker_archive(out, tmp_path / "work")
    diff_ids = archive.config["rootfs"]["diff_ids"]
    assert diff_ids == [base_diff_id, digest]
