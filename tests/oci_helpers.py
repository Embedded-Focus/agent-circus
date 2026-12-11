"""Shared fake Registry v2 server for the OCI tests.

The server runs on ``127.0.0.1`` with a random port and serves
in-memory manifests and blobs. Every ``/v2`` request needs the bearer
token that its ``/token`` endpoint issues; see :class:`FakeRegistry`
for the token expiry knobs.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import threading
import urllib.parse
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import RegistryClient

INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"
ZSTD_LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+zstd"


def sha256_hex(data: bytes) -> str:
    """Return the ``sha256:`` digest of ``data``."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


@dataclass
class FakeRegistry:
    """In-memory image data and request counters for the test server.

    :ivar token_issue_count: Number of tokens issued; the valid token is
        always ``t<token_issue_count>``, so an older token is expired.
    :ivar token_expiry_after: When set, the first issued token stops
        being accepted after this many authorized ``/v2`` requests; a
        later token is accepted normally.
    :ivar reject_all_tokens: When set, every token is rejected, so a
        pull can never succeed.
    :ivar reject_with_403: When set, an authorized request gets 403
        instead of the content.
    :ivar truncated: Digests of blobs that the server announces larger
        than it sends, then closes the connection.
    :ivar bad_length: Digests of blobs that the server announces with
        the invalid ``Content-Length`` ``abc``, then closes the
        connection.
    """

    host: str = ""
    manifests: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    blobs: dict[str, bytes] = field(default_factory=dict)
    blob_requests: int = 0
    manifest_requests: int = 0
    token_issue_count: int = 0
    accepted_v2_requests: int = 0
    token_expiry_after: int | None = None
    expired_token: str | None = None
    reject_all_tokens: bool = False
    reject_with_403: bool = False
    truncated: set[str] = field(default_factory=set)
    bad_length: set[str] = field(default_factory=set)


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

    def _forbidden(self) -> None:
        body = b'{"errors": [{"code": "DENIED"}]}'
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        server = self.server
        assert isinstance(server, _TestServer)
        fake = server.fake
        token = f"t{fake.token_issue_count}"
        if (
            fake.reject_all_tokens
            or self.headers.get("Authorization") != f"Bearer {token}"
        ):
            self._challenge()
            return False
        if fake.reject_with_403:
            self._forbidden()
            return False
        if (
            fake.token_expiry_after is not None
            and fake.accepted_v2_requests >= fake.token_expiry_after
            and fake.expired_token is None
        ):
            fake.expired_token = token
        if token == fake.expired_token:
            self._challenge()
            return False
        fake.accepted_v2_requests += 1
        return True

    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, _TestServer)
        fake = server.fake
        path = urllib.parse.urlsplit(self.path).path
        if path == "/token":
            fake.token_issue_count += 1
            self._serve(
                "application/json",
                json.dumps({"token": f"t{fake.token_issue_count}"}).encode(),
            )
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
            digest = path.rsplit("/", 1)[1]
            blob = fake.blobs.get(digest)
            if blob is None:
                self.send_response(404)
                self.end_headers()
                return
            if digest in fake.bad_length:
                # Announce a Content-Length that is not a number, then
                # break off.
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", "abc")
                self.end_headers()
                self.wfile.write(blob)
                self.close_connection = True
                return
            if digest in fake.truncated:
                # Announce more bytes than sent, then break off.
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(blob) + 100))
                self.end_headers()
                self.wfile.write(blob)
                self.close_connection = True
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


@contextmanager
def serve_fake_registry() -> Generator[FakeRegistry, None, None]:
    """Run one fake registry server for the duration of the block.

    :yields: The :class:`FakeRegistry` the server serves; ``host`` is
        set to ``127.0.0.1:<port>``.
    """
    fake = FakeRegistry()
    server = _TestServer(fake)
    fake.host = f"127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


@dataclass
class ImageFixture:
    """Digests of one index image with an amd64 and an arm64 manifest."""

    manifests: dict[str, str]
    configs: dict[str, str]
    layers: dict[str, str]


def add_index_image(fake: FakeRegistry) -> ImageFixture:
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
        manifests[arch] = digest
        configs[arch] = sha256_hex(config_bytes)
        layers[arch] = sha256_hex(layer_blob)
        fake.manifests[digest] = (MANIFEST_MEDIA_TYPE, manifest_bytes)
        fake.blobs[sha256_hex(config_bytes)] = config_bytes
        fake.blobs[sha256_hex(layer_blob)] = layer_blob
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


def add_zstd_image(fake: FakeRegistry) -> None:
    """Add an amd64 manifest whose layer has a zstd media type."""
    config_bytes = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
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
                "mediaType": ZSTD_LAYER_MEDIA_TYPE,
                "digest": sha256_hex(b"zstd-bytes"),
                "size": 10,
            }
        ],
    }
    manifest_bytes = json.dumps(manifest).encode()
    fake.manifests["zstd"] = (MANIFEST_MEDIA_TYPE, manifest_bytes)


def make_client(fake: FakeRegistry, tag: str = "1") -> RegistryClient:
    """Build a RegistryClient for the test image ``test/app:<tag>``."""
    return RegistryClient(
        parse_reference(f"{fake.host}/test/app:{tag}"),
        scheme="http",
        timeout=5.0,
    )


def add_image_with_label(fake: FakeRegistry, label_value: str) -> str:
    """Add an amd64 index image whose config carries an image-api label.

    :param fake: Registry to extend; the image is served under the tag
        ``1`` and its manifest also under its digest.
    :param label_value: Value of the ``io.agent-circus.image-api`` label.
    :returns: The manifest digest of the platform manifest.
    """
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
    fake.manifests[digest] = (MANIFEST_MEDIA_TYPE, manifest_bytes)
    fake.blobs[sha256_hex(config_bytes)] = config_bytes
    fake.blobs[sha256_hex(layer_blob)] = layer_blob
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
    fake.manifests["1"] = (INDEX_MEDIA_TYPE, index_bytes)
    return digest
