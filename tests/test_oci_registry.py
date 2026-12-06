"""Tests for the registry client, using a local fake Registry v2 server."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import RegistryClient, _NoAuthOnCrossHostRedirect

INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"
ZSTD_LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+zstd"

TOKEN = "t"


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


@dataclass
class FakeRegistry:
    """In-memory image data and request counters for the test server."""

    host: str = ""
    manifests: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    blobs: dict[str, bytes] = field(default_factory=dict)
    blob_requests: int = 0
    manifest_requests: int = 0


class _Handler(BaseHTTPRequestHandler):
    """Serves the fake registry data; every /v2 request needs the token."""

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _serve(self, content_type: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _challenge(self) -> None:
        server = self.server
        assert isinstance(server, _TestServer)
        body = b'{"errors": [{"code": "UNAUTHORIZED"}]}'
        self.send_response(401)
        self.send_header(
            "WWW-Authenticate",
            f'Bearer realm="http://{server.fake.host}/token",service="test"',
        )
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {TOKEN}":
            return True
        self._challenge()
        return False

    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, _TestServer)
        fake = server.fake
        path = urllib.parse.urlsplit(self.path).path
        if path == "/token":
            self._serve("application/json", json.dumps({"token": TOKEN}).encode())
            return
        if self.path.startswith("/v2/") and "/manifests/" in self.path:
            if not self._authorized():
                return
            fake.manifest_requests += 1
            entry = fake.manifests.get(path.rsplit("/", 1)[1])
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            self._serve(entry[0], entry[1])
            return
        if self.path.startswith("/v2/") and "/blobs/" in self.path:
            if not self._authorized():
                return
            fake.blob_requests += 1
            blob = fake.blobs.get(path.rsplit("/", 1)[1])
            if blob is None:
                self.send_response(404)
                self.end_headers()
                return
            self._serve("application/octet-stream", blob)
            return
        self.send_response(404)
        self.end_headers()


class _TestServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, fake: FakeRegistry) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.fake = fake


@pytest.fixture()
def registry() -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    server = _TestServer(fake)
    fake.host = f"127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield fake
    server.shutdown()
    server.server_close()


@dataclass
class ImageFixture:
    """Digests of one index image with an amd64 and an arm64 manifest."""

    manifests: dict[str, str]
    configs: dict[str, str]
    layers: dict[str, str]


def _add_index_image(fake: FakeRegistry) -> ImageFixture:
    """Add an index image with one manifest and two blobs per architecture."""
    manifests: dict[str, str] = {}
    configs: dict[str, str] = {}
    layers: dict[str, str] = {}
    for arch in ("amd64", "arm64"):
        layer_content = f"{arch}-layer-content".encode()
        layer_blob = gzip.compress(layer_content)
        config = {
            "architecture": arch,
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [_sha256(layer_content)]},
        }
        config_bytes = json.dumps(config).encode()
        manifest = {
            "schemaVersion": 2,
            "mediaType": MANIFEST_MEDIA_TYPE,
            "config": {
                "mediaType": CONFIG_MEDIA_TYPE,
                "digest": _sha256(config_bytes),
                "size": len(config_bytes),
            },
            "layers": [
                {
                    "mediaType": LAYER_MEDIA_TYPE,
                    "digest": _sha256(layer_blob),
                    "size": len(layer_blob),
                }
            ],
        }
        manifest_bytes = json.dumps(manifest).encode()
        digest = _sha256(manifest_bytes)
        manifests[arch] = digest
        configs[arch] = _sha256(config_bytes)
        layers[arch] = _sha256(layer_blob)
        fake.manifests[digest] = (MANIFEST_MEDIA_TYPE, manifest_bytes)
        fake.blobs[_sha256(config_bytes)] = config_bytes
        fake.blobs[_sha256(layer_blob)] = layer_blob
    index = {
        "schemaVersion": 2,
        "mediaType": INDEX_MEDIA_TYPE,
        "manifests": [
            {
                "digest": manifests["amd64"],
                "mediaType": MANIFEST_MEDIA_TYPE,
                "platform": {"os": "linux", "architecture": "amd64"},
            },
            {
                "digest": manifests["arm64"],
                "mediaType": MANIFEST_MEDIA_TYPE,
                "platform": {"os": "linux", "architecture": "arm64"},
            },
        ],
    }
    index_bytes = json.dumps(index).encode()
    fake.manifests["1"] = (INDEX_MEDIA_TYPE, index_bytes)
    fake.manifests["latest"] = (INDEX_MEDIA_TYPE, index_bytes)
    return ImageFixture(manifests=manifests, configs=configs, layers=layers)


def _add_zstd_image(fake: FakeRegistry) -> None:
    """Add an amd64 manifest whose layer has a zstd media type."""
    config_bytes = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "config": {
            "mediaType": CONFIG_MEDIA_TYPE,
            "digest": _sha256(config_bytes),
            "size": len(config_bytes),
        },
        "layers": [
            {
                "mediaType": ZSTD_LAYER_MEDIA_TYPE,
                "digest": _sha256(b"zstd-bytes"),
                "size": 10,
            }
        ],
    }
    manifest_bytes = json.dumps(manifest).encode()
    fake.manifests["zstd"] = (MANIFEST_MEDIA_TYPE, manifest_bytes)


def _client(fake: FakeRegistry, tag: str = "1") -> RegistryClient:
    return RegistryClient(
        parse_reference(f"{fake.host}/test/app:{tag}"),
        scheme="http",
        timeout=5.0,
    )


def test_pull_follows_token_challenge_and_index(
    registry: FakeRegistry, tmp_path: Path
) -> None:
    image = _add_index_image(registry)
    cache = BlobCache(tmp_path)
    pulled = _client(registry).pull(cache, platform="linux/amd64")
    assert pulled.manifest_digest == image.manifests["amd64"]
    assert pulled.platform == "linux/amd64"
    assert pulled.config["architecture"] == "amd64"
    assert pulled.config_digest == image.configs["amd64"]
    assert pulled.layer_digests == (image.layers["amd64"],)
    assert pulled.layer_media_types == (LAYER_MEDIA_TYPE,)
    assert pulled.reference == parse_reference(f"{registry.host}/test/app:1")
    assert cache.has(image.configs["amd64"])
    assert cache.has(image.layers["amd64"])
    assert registry.blob_requests == 2


def test_pull_selects_requested_platform(
    registry: FakeRegistry, tmp_path: Path
) -> None:
    image = _add_index_image(registry)
    pulled = _client(registry).pull(BlobCache(tmp_path), platform="linux/arm64")
    assert pulled.manifest_digest == image.manifests["arm64"]
    assert pulled.config["architecture"] == "arm64"


def test_pull_skips_cached_blobs(registry: FakeRegistry, tmp_path: Path) -> None:
    _add_index_image(registry)
    cache = BlobCache(tmp_path)
    for digest, blob in registry.blobs.items():
        cache.add_stream(digest, io.BytesIO(blob))
    requests_before = registry.blob_requests
    _client(registry).pull(cache, platform="linux/amd64")
    assert registry.blob_requests == requests_before


def test_pull_rejects_zstd_layers_before_download(
    registry: FakeRegistry, tmp_path: Path
) -> None:
    _add_zstd_image(registry)
    with pytest.raises(OciError, match="zstd"):
        _client(registry, tag="zstd").pull(BlobCache(tmp_path), platform="linux/amd64")
    assert registry.blob_requests == 0


def test_pull_reports_missing_image(registry: FakeRegistry, tmp_path: Path) -> None:
    _add_index_image(registry)
    with pytest.raises(OciError, match="was not found"):
        _client(registry, tag="missing").pull(
            BlobCache(tmp_path), platform="linux/amd64"
        )


def test_pull_reports_missing_platform(registry: FakeRegistry, tmp_path: Path) -> None:
    _add_index_image(registry)
    with pytest.raises(OciError, match="has no variant"):
        _client(registry).pull(BlobCache(tmp_path), platform="linux/riscv64")


def test_pull_rejects_corrupt_blob(registry: FakeRegistry, tmp_path: Path) -> None:
    image = _add_index_image(registry)
    registry.blobs[image.layers["amd64"]] = b"corrupt-content"
    with pytest.raises(OciError, match="Digest mismatch"):
        _client(registry).pull(BlobCache(tmp_path), platform="linux/amd64")


def test_pull_verifies_manifest_digest(registry: FakeRegistry, tmp_path: Path) -> None:
    image = _add_index_image(registry)
    # Serve other bytes under the manifest digest of the amd64 variant.
    fake_manifest: dict[str, Any] = {"schemaVersion": 2}
    registry.manifests[image.manifests["amd64"]] = (
        MANIFEST_MEDIA_TYPE,
        json.dumps(fake_manifest).encode(),
    )
    with pytest.raises(OciError, match="Digest mismatch"):
        _client(registry).pull(BlobCache(tmp_path), platform="linux/amd64")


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
