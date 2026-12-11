"""Tests for the registry client, using a local fake Registry v2 server."""

from __future__ import annotations

import hashlib
import io
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from oci_helpers import (
    CONFIG_MEDIA_TYPE,
    INDEX_MEDIA_TYPE,
    LAYER_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    FakeRegistry,
    add_index_image,
    add_zstd_image,
    make_client,
    sha256_hex,
)

from agent_circus.exceptions import OciError
from agent_circus.oci import registry as registry_mod
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import (
    RegistryClient,
    _NoAuthOnCrossHostRedirect,
    cached_image,
)


def test_pull_follows_token_challenge_and_index(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    pulled = make_client(oci_registry).pull(cache, platform="linux/amd64")
    assert pulled.manifest_digest == image.manifests["amd64"]
    assert pulled.platform == "linux/amd64"
    assert pulled.config["architecture"] == "amd64"
    assert pulled.config_digest == image.configs["amd64"]
    assert pulled.layer_digests == (image.layers["amd64"],)
    assert pulled.layer_media_types == (LAYER_MEDIA_TYPE,)
    assert pulled.reference == parse_reference(f"{oci_registry.host}/test/app:1")
    assert cache.has(image.configs["amd64"])
    assert cache.has(image.layers["amd64"])
    assert oci_registry.blob_requests == 2


def test_pull_selects_requested_platform(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    pulled = make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/arm64")
    assert pulled.manifest_digest == image.manifests["arm64"]
    assert pulled.config["architecture"] == "arm64"


def test_pull_skips_cached_blobs(oci_registry: FakeRegistry, tmp_path: Path) -> None:
    add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    for digest, blob in oci_registry.blobs.items():
        cache.add_stream(digest, io.BytesIO(blob))
    requests_before = oci_registry.blob_requests
    make_client(oci_registry).pull(cache, platform="linux/amd64")
    assert oci_registry.blob_requests == requests_before


def test_pull_rejects_zstd_layers_before_download(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_zstd_image(oci_registry)
    with pytest.raises(OciError, match="zstd"):
        make_client(oci_registry, tag="zstd").pull(
            BlobCache(tmp_path), platform="linux/amd64"
        )
    assert oci_registry.blob_requests == 0


def test_pull_reports_missing_image(oci_registry: FakeRegistry, tmp_path: Path) -> None:
    add_index_image(oci_registry)
    with pytest.raises(OciError, match="was not found"):
        make_client(oci_registry, tag="missing").pull(
            BlobCache(tmp_path), platform="linux/amd64"
        )


def test_pull_reports_missing_platform(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    with pytest.raises(OciError, match="has no variant"):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/riscv64")


def test_pull_rejects_corrupt_blob(oci_registry: FakeRegistry, tmp_path: Path) -> None:
    image = add_index_image(oci_registry)
    oci_registry.blobs[image.layers["amd64"]] = b"corrupt-content"
    with pytest.raises(OciError, match="Digest mismatch"):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")


def test_pull_verifies_manifest_digest(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    # Serve other bytes under the manifest digest of the amd64 variant.
    fake_manifest: dict[str, Any] = {"schemaVersion": 2}
    oci_registry.manifests[image.manifests["amd64"]] = (
        MANIFEST_MEDIA_TYPE,
        json.dumps(fake_manifest).encode(),
    )
    with pytest.raises(OciError, match="Digest mismatch"):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")


def test_resolve_rejects_document_that_does_not_match_pinned_digest(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    wrong = "sha256:" + "cd" * 32
    # Serve the real manifest under the wrong digest so the fetch
    # succeeds and the digest check must catch it.
    oci_registry.manifests[wrong] = oci_registry.manifests[image.manifests["amd64"]]
    client = RegistryClient(
        parse_reference(f"{oci_registry.host}/test/app@{wrong}"),
        scheme="http",
        timeout=5.0,
    )
    with pytest.raises(OciError, match=f"Digest mismatch for {wrong}"):
        client.resolve("linux/amd64")


def test_pull_refreshes_expired_token(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    # The first token is accepted for two /v2 requests only; the layer
    # download then gets a 401 and the client must fetch a new token.
    oci_registry.token_expiry_after = 2
    pulled = make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")
    assert pulled.manifest_digest == image.manifests["amd64"]
    assert oci_registry.token_issue_count == 2


def test_pull_fails_when_refreshed_token_is_also_rejected(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    oci_registry.reject_all_tokens = True
    with pytest.raises(OciError, match="was denied"):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")
    # Exactly one refresh after the first token, then the client stops.
    assert oci_registry.token_issue_count == 2


def test_pull_reports_malformed_manifest_entries(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    config_bytes = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
    config_digest = f"sha256:{hashlib.sha256(config_bytes).hexdigest()}"
    oci_registry.blobs[config_digest] = config_bytes

    def manifest(
        config: dict[str, Any], layers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "schemaVersion": 2,
            "mediaType": MANIFEST_MEDIA_TYPE,
            "config": config,
            "layers": layers,
        }

    good_config = {
        "mediaType": CONFIG_MEDIA_TYPE,
        "digest": config_digest,
        "size": len(config_bytes),
    }
    oci_registry.manifests["badindex"] = (
        INDEX_MEDIA_TYPE,
        json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": INDEX_MEDIA_TYPE,
                "manifests": [
                    {
                        "mediaType": MANIFEST_MEDIA_TYPE,
                        "platform": {"os": "linux", "architecture": "amd64"},
                    }
                ],
            }
        ).encode(),
    )
    oci_registry.manifests["badconfig"] = (
        MANIFEST_MEDIA_TYPE,
        json.dumps(
            manifest(
                {"mediaType": CONFIG_MEDIA_TYPE, "digest": 123, "size": 3},
                [
                    {
                        "mediaType": LAYER_MEDIA_TYPE,
                        "digest": "sha256:" + "aa" * 32,
                        "size": 1,
                    }
                ],
            )
        ).encode(),
    )
    oci_registry.manifests["badlayer"] = (
        MANIFEST_MEDIA_TYPE,
        json.dumps(
            manifest(
                good_config,
                [{"digest": "sha256:" + "aa" * 32, "size": 1}],
            )
        ).encode(),
    )
    for tag in ("badindex", "badconfig", "badlayer"):
        with pytest.raises(OciError, match="Unexpected manifest"):
            make_client(oci_registry, tag=tag).pull(
                BlobCache(tmp_path), platform="linux/amd64"
            )


def test_pull_reports_missing_blob(oci_registry: FakeRegistry, tmp_path: Path) -> None:
    image = add_index_image(oci_registry)
    del oci_registry.blobs[image.layers["amd64"]]
    with pytest.raises(
        OciError, match=f"Blob {image.layers['amd64']} of .* was not found"
    ):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")


def test_pull_reports_truncated_blob_download(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    # The server announces more bytes than it sends and closes the
    # connection; the read must fail with OciError, not IncompleteRead.
    oci_registry.truncated.add(image.layers["amd64"])
    with pytest.raises(OciError, match="the download of blob"):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")


def test_pull_reports_invalid_content_length(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    digest = image.layers["amd64"]
    # The server announces a Content-Length that is not a number; the
    # pull must fail with OciError, not ValueError.
    oci_registry.bad_length.add(digest)
    cache = BlobCache(tmp_path)
    with pytest.raises(OciError, match="invalid Content-Length"):
        make_client(oci_registry).pull(cache, platform="linux/amd64")
    assert not cache.has(digest)


def test_pull_does_not_retry_a_forbidden_request(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    oci_registry.reject_with_403 = True
    with pytest.raises(OciError, match="was denied"):
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")
    # One token fetch for the initial 401, and no retry after the 403.
    assert oci_registry.token_issue_count == 1


def test_resolve_accepts_a_matching_pinned_digest(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    digest = image.manifests["amd64"]
    client = RegistryClient(
        parse_reference(f"{oci_registry.host}/test/app@{digest}"),
        scheme="http",
        timeout=5.0,
    )
    resolved_digest, _ = client.resolve("linux/amd64")
    assert resolved_digest == digest


def test_resolve_hashes_pinned_manifest_once(
    oci_registry: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = add_index_image(oci_registry)
    digest = image.manifests["amd64"]
    client = RegistryClient(
        parse_reference(f"{oci_registry.host}/test/app@{digest}"),
        scheme="http",
        timeout=5.0,
    )
    hashed: list[bytes] = []
    original = registry_mod._digest_of

    def counting(raw: bytes) -> str:
        hashed.append(raw)
        return original(raw)

    monkeypatch.setattr(registry_mod, "_digest_of", counting)
    resolved_digest, _ = client.resolve("linux/amd64")
    assert resolved_digest == digest
    assert hashed == [oci_registry.manifests[digest][1]]


def test_pull_stores_manifest_in_cache(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    pulled = make_client(oci_registry).pull(cache, platform="linux/amd64")
    assert cache.has(pulled.manifest_digest)
    assert (
        cache.path(pulled.manifest_digest).read_bytes()
        == (oci_registry.manifests[pulled.manifest_digest][1])
    )


def test_pull_of_index_stores_platform_manifest(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    pulled = make_client(oci_registry).pull(cache, platform="linux/amd64")
    # The cache holds the platform manifest, not the index.
    index_digest = sha256_hex(oci_registry.manifests["1"][1])
    assert pulled.manifest_digest == image.manifests["amd64"]
    assert pulled.manifest_digest != index_digest
    assert cache.has(pulled.manifest_digest)


def test_cached_image_rebuilds_pulled_image(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    client = make_client(oci_registry)
    pulled = client.pull(cache, platform="linux/amd64")
    reference = parse_reference(f"{oci_registry.host}/test/app:1")
    # Stop the server: cached_image must not use the network.
    oci_registry.host = "stopped:0"
    rebuilt = cached_image(cache, reference, pulled.manifest_digest, "linux/amd64")
    assert rebuilt == pulled


def test_cached_image_returns_none_when_layer_missing(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    image = add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    client = make_client(oci_registry)
    pulled = client.pull(cache, platform="linux/amd64")
    reference = parse_reference(f"{oci_registry.host}/test/app:1")
    cache.path(image.layers["amd64"]).unlink()
    assert cached_image(cache, reference, pulled.manifest_digest, "linux/amd64") is None


def test_cached_image_returns_none_when_manifest_missing(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    cache = BlobCache(tmp_path)
    client = make_client(oci_registry)
    pulled = client.pull(cache, platform="linux/amd64")
    reference = parse_reference(f"{oci_registry.host}/test/app:1")
    cache.path(pulled.manifest_digest).unlink()
    assert cached_image(cache, reference, pulled.manifest_digest, "linux/amd64") is None


def test_pull_error_message_does_not_leak_the_token(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_index_image(oci_registry)
    oci_registry.reject_all_tokens = True
    with pytest.raises(OciError) as excinfo:
        make_client(oci_registry).pull(BlobCache(tmp_path), platform="linux/amd64")
    message = str(excinfo.value)
    assert "Bearer" not in message
    assert "t1" not in message
    assert "t2" not in message


def test_redirect_drops_authorization_for_other_host() -> None:
    handler = _NoAuthOnCrossHostRedirect()
    request = urllib.request.Request(
        "http://registry.example/v2/test/app/blobs/sha256:" + "ab" * 32
    )
    request.add_header("Authorization", "Bearer secret")
    same_host = handler.redirect_request(
        request, None, 302, "Found", {}, "http://registry.example/redirected"
    )
    assert same_host is not None
    assert same_host.headers.get("Authorization") == "Bearer secret"
    other_host = handler.redirect_request(
        request, None, 302, "Found", {}, "http://cdn.example/redirected"
    )
    assert other_host is not None
    assert other_host.headers.get("Authorization") is None
