"""Tests for the stored base image and its load into msb."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from harness_helpers import FakeInvoker
from oci_helpers import FakeRegistry, add_index_image, make_client

from agent_circus.base_image import (
    BASE_TAG_REPOSITORY,
    ensure_base_loaded,
    ensure_stored_base,
    stored_base,
)
from agent_circus.exceptions import MsbCommandError, OciError
from agent_circus.msb import MsbInvoker
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.state import default_state_path, save_base_state


def _environ(tmp_path: Path) -> dict[str, str]:
    """Environment dict with XDG and HOME folders below *tmp_path*."""
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }


def _state_path(tmp_path: Path) -> Path:
    return default_state_path(_environ(tmp_path))


def _client_factory(scheme_registry_host: str):
    """Build a client_factory bound to the fake registry host."""

    def factory(reference):
        from agent_circus.oci.registry import RegistryClient

        # Replace the registry host with the fake one; the configured
        # reference must be pullable, so the test uses a reference whose
        # registry is the fake host already.
        return RegistryClient(reference, scheme="http", timeout=5.0)

    return factory


def _pull_from_fake(oci_registry: FakeRegistry, tmp_path: Path, **kwargs: Any):
    """Pull the fake image into a cache with the given keyword options."""
    cache = BlobCache(tmp_path / "blobs")
    client = make_client(oci_registry)
    pulled = client.pull(cache, platform="linux/amd64")
    return cache, pulled


def _fake_registry_with_label(oci_registry: FakeRegistry, label_value: str) -> None:
    """Rebuild the fake image with an image-api label on the config."""
    import gzip

    from oci_helpers import (
        CONFIG_MEDIA_TYPE,
        LAYER_MEDIA_TYPE,
        MANIFEST_MEDIA_TYPE,
        sha256_hex,
    )

    layer_content = b"amd64-layer-content"
    layer_blob = gzip.compress(layer_content)
    config = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": {"io.agent-circus.image-api": label_value}},
        "rootfs": {"type": "layers", "diff_ids": [sha256_hex(layer_content)]},
    }
    config_bytes = json.dumps(config).encode()
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "config": {
            "mediaType": CONFIG_MEDIA_TYPE,
            "digest": sha256_hex(config_bytes),
            "size": len(config_bytes),
        },
        "layers": [
            {
                "mediaType": LAYER_MEDIA_TYPE,
                "digest": sha256_hex(layer_blob),
                "size": len(layer_blob),
            }
        ],
    }
    manifest_bytes = json.dumps(manifest).encode()
    digest = sha256_hex(manifest_bytes)
    oci_registry.manifests["amd64"] = (MANIFEST_MEDIA_TYPE, manifest_bytes)
    oci_registry.manifests[digest] = (MANIFEST_MEDIA_TYPE, manifest_bytes)
    oci_registry.blobs[sha256_hex(config_bytes)] = config_bytes
    oci_registry.blobs[sha256_hex(layer_blob)] = layer_blob
    index = {
        "schemaVersion": 2,
        "manifests": [
            {
                "digest": digest,
                "mediaType": MANIFEST_MEDIA_TYPE,
                "platform": {"os": "linux", "architecture": "amd64"},
            }
        ],
    }
    index_bytes = json.dumps(index).encode()
    oci_registry.manifests["1"] = (
        "application/vnd.oci.image.index.v1+json",
        index_bytes,
    )


def _store_pulled_base(
    oci_registry: FakeRegistry,
    tmp_path: Path,
    reference: str,
) -> None:
    """Pull the fake image and write the state file for it."""
    from agent_circus.oci.state import BaseImageState

    _cache, pulled = _pull_from_fake(oci_registry, tmp_path)
    state = BaseImageState(
        reference=reference,
        manifest_digest=pulled.manifest_digest,
        platform="linux/amd64",
        image_api="1.0.0-rc.2",
        pulled_at="2026-12-11T00:00:00Z",
    )
    save_base_state(_state_path(tmp_path), state)


def test_ensure_stored_base_pulls_and_saves_state_when_none_stored(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache = BlobCache(tmp_path / "blobs")

    def factory(ref):
        return make_client(oci_registry)

    base = ensure_stored_base(
        reference,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
        client_factory=factory,
        now=lambda: __import__("datetime").datetime(2026, 12, 11, 8, 0, 0),
    )
    assert base.pulled is True
    assert base.image_api.major == 1
    state = json.loads(_state_path(tmp_path).read_text())["base"]
    assert state["reference"] == reference
    assert state["manifest_digest"] == base.image.manifest_digest
    assert state["pulled_at"] == "2026-12-11T08:00:00Z"


def test_ensure_stored_base_uses_cache_without_network(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache = BlobCache(tmp_path / "blobs")

    def factory(ref):
        return make_client(oci_registry)

    ensure_stored_base(
        reference,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
        client_factory=factory,
    )
    # Stop the server: the second call must not use the network.
    oci_registry.host = "stopped:0"
    base = ensure_stored_base(
        reference,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
        client_factory=factory,
    )
    assert base is not None
    assert base.pulled is False


def test_ensure_stored_base_pulls_again_when_reference_changes(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    other = f"{oci_registry.host}/test/other:1"
    _store_pulled_base(oci_registry, tmp_path, reference)
    cache = BlobCache(tmp_path / "blobs")
    base = ensure_stored_base(
        other,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
    )
    assert base.pulled is True
    state = json.loads(_state_path(tmp_path).read_text())["base"]
    assert state["reference"] == other


def test_ensure_stored_base_pulls_again_when_layer_blob_missing(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    _store_pulled_base(oci_registry, tmp_path, reference)
    cache = BlobCache(tmp_path / "blobs")
    # Delete every blob: the stored base is then unusable.
    for blob in (tmp_path / "blobs" / "sha256").iterdir():
        blob.unlink()
    base = ensure_stored_base(
        reference,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
    )
    assert base.pulled is True


def test_ensure_stored_base_rejects_missing_label(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    reference = f"{oci_registry.host}/test/app:1"
    cache = BlobCache(tmp_path / "blobs")
    with pytest.raises(OciError, match=r"has no io\.agent-circus\.image-api label"):
        ensure_stored_base(
            reference,
            cache,
            _state_path(tmp_path),
            platform="linux/amd64",
            client_factory=lambda ref: make_client(oci_registry),
        )
    assert not _state_path(tmp_path).exists()


def test_ensure_stored_base_rejects_other_major(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "2.0.0")
    reference = f"{oci_registry.host}/test/app:1"
    cache = BlobCache(tmp_path / "blobs")
    with pytest.raises(
        OciError,
        match=r"has image-api 2\.0\.0, but this agent-circus needs 1\.x, at "
        r"least 1\.0\.0",
    ):
        ensure_stored_base(
            reference,
            cache,
            _state_path(tmp_path),
            platform="linux/amd64",
            client_factory=lambda ref: make_client(oci_registry),
        )
    assert not _state_path(tmp_path).exists()


def test_stored_base_msb_tag_uses_manifest_digest_prefix(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    _store_pulled_base(oci_registry, tmp_path, reference)
    cache = BlobCache(tmp_path / "blobs")
    base = stored_base(
        reference,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
    )
    assert base is not None
    hex12 = base.image.manifest_digest.removeprefix("sha256:")[:12]
    assert base.msb_tag == f"{BASE_TAG_REPOSITORY}:{hex12}"
    assert base.arch == "amd64"


def test_stored_base_returns_none_without_state(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    cache = BlobCache(tmp_path / "blobs")
    assert (
        stored_base(
            f"{oci_registry.host}/test/app:1",
            cache,
            _state_path(tmp_path),
            platform="linux/amd64",
        )
        is None
    )


def _image_inspect_args(tag: str) -> list[str]:
    from agent_circus.images import build_image_inspect_args

    return build_image_inspect_args(tag)


def test_ensure_base_loaded_skips_load_when_tag_exists(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    _store_pulled_base(oci_registry, tmp_path, reference)
    cache = BlobCache(tmp_path / "blobs")
    base = stored_base(reference, cache, _state_path(tmp_path), platform="linux/amd64")
    assert base is not None
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([ok])
    tar_dir = tmp_path / "tars"
    tag = ensure_base_loaded(cast(MsbInvoker, invoker), base, cache, tar_dir)
    assert tag == base.msb_tag
    assert len(invoker.calls) == 1
    assert invoker.calls[0] == _image_inspect_args(base.msb_tag)
    assert not list(tar_dir.glob("*.tar")) if tar_dir.exists() else True


def test_ensure_base_loaded_loads_and_deletes_archive(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    from agent_circus.images import build_load_args

    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    _store_pulled_base(oci_registry, tmp_path, reference)
    cache = BlobCache(tmp_path / "blobs")
    base = stored_base(reference, cache, _state_path(tmp_path), platform="linux/amd64")
    assert base is not None
    missing = subprocess.CompletedProcess([], 1, stdout="", stderr="not found")
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([missing, ok])
    tar_dir = tmp_path / "tars"
    tag = ensure_base_loaded(cast(MsbInvoker, invoker), base, cache, tar_dir)
    assert tag == base.msb_tag
    assert invoker.calls[1] == build_load_args(
        str(tar_dir / f"agent-circus-base-{base.msb_tag.split(':')[1]}.tar")
    )
    assert not list(tar_dir.glob("*.tar"))


def test_ensure_base_loaded_deletes_archive_when_load_fails(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    _fake_registry_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    _store_pulled_base(oci_registry, tmp_path, reference)
    cache = BlobCache(tmp_path / "blobs")
    base = stored_base(reference, cache, _state_path(tmp_path), platform="linux/amd64")
    assert base is not None
    missing = subprocess.CompletedProcess([], 1, stdout="", stderr="not found")
    invoker = FakeInvoker([missing, MsbCommandError("load failed", returncode=1)])
    tar_dir = tmp_path / "tars"
    with pytest.raises(MsbCommandError, match="load failed"):
        ensure_base_loaded(cast(MsbInvoker, invoker), base, cache, tar_dir)
    assert not list(tar_dir.glob("*.tar"))
