"""Minimal Registry v2 client for anonymous pulls of public images."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from agent_circus.exceptions import OciError
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.platform import (
    INDEX_MEDIA_TYPES,
    MANIFEST_MEDIA_TYPES,
    host_platform,
)
from agent_circus.oci.reference import ImageReference

logger = logging.getLogger(__name__)

_ZSTD_MARKER = "zstd"

_TOKEN_PARAMS = re.compile(r'(\w+)="([^"]*)"')


class CredentialProvider(Protocol):
    """Source of the Authorization value for registry token requests."""

    def token_request_auth(self, registry: str) -> str | None:
        """Return the Authorization header value for the token request.

        :param registry: Registry host that issued the challenge.
        :returns: Header value such as ``Basic ...``, or ``None`` for
            anonymous access.
        """
        ...


class AnonymousCredentials:
    """Credential provider for anonymous pulls of public images."""

    def token_request_auth(self, registry: str) -> str | None:
        """Return ``None``: anonymous token requests carry no header."""
        return None


@dataclass(frozen=True)
class PulledImage:
    """Description of a pulled image; its blobs are in the cache.

    :ivar reference: The image reference that was pulled.
    :ivar manifest_digest: Digest of the platform manifest.
    :ivar platform: Platform of the manifest, for example ``linux/amd64``.
    :ivar config_digest: Digest of the image config blob.
    :ivar config: Parsed image config JSON.
    :ivar layer_digests: Digests of the layer blobs, in manifest order.
    :ivar layer_media_types: Media type of each layer, in the same order.
    """

    reference: ImageReference
    manifest_digest: str
    platform: str
    config_digest: str
    config: dict[str, Any]
    layer_digests: tuple[str, ...]
    layer_media_types: tuple[str, ...]


class _NoAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect handler that drops the Authorization header on a new host.

    Blob requests can redirect to a different host (ghcr.io does this).
    A bearer token is issued for one registry and must not be sent to
    another host.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlsplit(req.full_url).hostname
            new_host = urllib.parse.urlsplit(new.full_url).hostname
            if old_host != new_host:
                new.headers.pop("Authorization", None)
        return new


def _content_length(value: str | None, registry: str, digest: str) -> int | None:
    """Convert a ``Content-Length`` header value to a byte count.

    :param value: Header value, or ``None`` when the header is missing.
    :param registry: Registry host, used in the error message.
    :param digest: Blob digest, used in the error message.
    :returns: The byte count, or ``None`` when the header is missing or
        empty.
    :raises OciError: When the value is not a sequence of digits.
    """
    if not value:
        return None
    if not re.fullmatch(r"[0-9]+", value):
        raise OciError(
            f"Registry {registry} sent an invalid Content-Length "
            f"{value!r} for blob {digest}."
        )
    return int(value)


class _VerifiedStream:
    """A binary stream that checks the announced Content-Length.

    Reading a response in chunks does not raise on a cleanly truncated
    download: the reads just return less data. This wrapper counts the
    received bytes and raises :class:`http.client.IncompleteRead` when
    the stream ends before the announced length arrived, so the caller
    can turn it into an OciError.
    """

    def __init__(self, response: Any, expected: int | None) -> None:
        """Wrap one HTTP response.

        :param response: Response object with ``read``.
        :param expected: Announced Content-Length in bytes, or ``None``
            when the response has none (then nothing is checked).
        """
        self._response = response
        self._expected = expected
        self._received = 0

    def read(self, size: int = -1) -> bytes:
        """Read one chunk and fail on an early end of stream.

        :param size: Maximum bytes to read; ``-1`` reads to the end.
        :returns: The chunk, possibly empty at the end of the stream.
        :raises http.client.IncompleteRead: When the stream ends before
            the announced Content-Length arrived.
        """
        chunk = self._response.read(size)
        if not chunk and self._expected is not None and self._received < self._expected:
            raise http.client.IncompleteRead(
                partial=bytes(self._received), expected=self._expected
            )
        self._received += len(chunk)
        return chunk

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)


def _digest_of(raw: bytes) -> str:
    """Return the ``sha256:`` digest of raw document bytes."""
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _parse_manifest(
    manifest: dict[str, Any], label: str
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Extract the config digest and the layers of a platform manifest.

    :param manifest: Parsed platform manifest.
    :param label: Text for the error messages, for example the image
        reference or the cache path.
    :returns: ``(config digest, layer digests, layer media types)``.
    :raises OciError: When the config entry or the layer list is
        missing, a digest or media type is not a string, or a layer is
        zstd-compressed.
    """
    config_info = manifest.get("config")
    layer_entries = manifest.get("layers")
    if not isinstance(config_info, dict) or not isinstance(layer_entries, list):
        raise OciError(f"Unexpected manifest for {label}.")
    config_digest = config_info.get("digest")
    if not isinstance(config_digest, str) or not config_digest:
        raise OciError(f"Unexpected manifest for {label}.")
    if (
        not isinstance(config_info.get("mediaType"), str)
        or not config_info["mediaType"]
    ):
        raise OciError(f"Unexpected manifest for {label}.")
    validated: list[tuple[str, str]] = []
    for layer in layer_entries:
        if not isinstance(layer, dict):
            raise OciError(f"Unexpected manifest for {label}.")
        digest = layer.get("digest")
        media_type = layer.get("mediaType")
        if not isinstance(digest, str) or not digest:
            raise OciError(f"Unexpected manifest for {label}.")
        if not isinstance(media_type, str) or not media_type:
            raise OciError(f"Unexpected manifest for {label}.")
        if _ZSTD_MARKER in media_type:
            raise OciError(
                f"Image {label} uses zstd-compressed layers, which are not supported."
            )
        validated.append((digest, media_type))
    return (
        config_digest,
        tuple(digest for digest, _ in validated),
        tuple(media for _, media in validated),
    )


def cached_image(
    cache: BlobCache,
    reference: ImageReference,
    manifest_digest: str,
    platform: str,
) -> PulledImage | None:
    """Rebuild a pulled image from the blob cache alone.

    The cache must hold the manifest, the config, and every layer blob.
    The function never uses the network; a missing or invalid blob makes
    the rebuild fail with ``None`` (the cache is a cache, the caller
    pulls again).

    :param cache: Blob cache that holds the image blobs.
    :param reference: Image reference stored in the result.
    :param manifest_digest: Digest of the platform manifest.
    :param platform: Platform of the manifest, for example
        ``linux/amd64``.
    :returns: The rebuilt image, or ``None`` when the cache cannot
        provide the image.
    """
    if not cache.has(manifest_digest):
        logger.debug("Manifest %s is not in the cache", manifest_digest)
        return None
    try:
        manifest_raw = cache.path(manifest_digest).read_bytes()
        manifest = json.loads(manifest_raw)
        if not isinstance(manifest, dict):
            raise OciError(
                f"Manifest {manifest_digest} in the cache is not a JSON object"
            )
        config_digest, layer_digests, layer_media_types = _parse_manifest(
            manifest, str(reference)
        )
    except (json.JSONDecodeError, OciError) as error:
        logger.debug(
            "Manifest %s in the cache is not valid: %s", manifest_digest, error
        )
        return None
    if not cache.has(config_digest) or not all(
        cache.has(digest) for digest in layer_digests
    ):
        logger.debug("Config or layer blobs of %s are not in the cache", reference)
        return None
    try:
        config = json.loads(cache.path(config_digest).read_bytes())
    except (json.JSONDecodeError, OSError) as error:
        logger.debug("Config blob %s is not valid JSON: %s", config_digest, error)
        return None
    if not isinstance(config, dict):
        logger.debug("Config blob %s is not a JSON object", config_digest)
        return None
    return PulledImage(
        reference=reference,
        manifest_digest=manifest_digest,
        platform=platform,
        config_digest=config_digest,
        config=config,
        layer_digests=layer_digests,
        layer_media_types=layer_media_types,
    )


class RegistryClient:
    """Pulls one image reference from a Registry v2 server.

    The client follows the bearer-token challenge, keeps the token for
    later requests, picks the platform manifest from an image index, and
    checks every digest. Downloaded blobs go into the given cache; blobs
    that the cache already holds are not downloaded again.
    """

    def __init__(
        self,
        reference: ImageReference,
        *,
        credentials: CredentialProvider | None = None,
        timeout: float = 60.0,
        scheme: str = "https",
    ) -> None:
        """Prepare a client for one image reference.

        :param reference: Image to pull.
        :param credentials: Credential provider for the token request;
            defaults to :class:`AnonymousCredentials`.
        :param timeout: Timeout in seconds for each HTTP request.
        :param scheme: URL scheme of the registry; tests use ``http``.
        """
        self._reference = reference
        self._credentials = (
            credentials if credentials is not None else AnonymousCredentials()
        )
        self._timeout = timeout
        self._scheme = scheme
        self._token: str | None = None
        self._opener = urllib.request.build_opener(_NoAuthOnCrossHostRedirect())

    @property
    def _base(self) -> str:
        return (
            f"{self._scheme}://{self._reference.registry}"
            f"/v2/{self._reference.repository}"
        )

    def resolve(self, platform: str) -> tuple[str, dict[str, Any]]:
        """Fetch the manifest of one platform.

        When the registry answers with an image index, the entry whose
        ``os`` and ``architecture`` match is fetched next and checked
        against its digest.

        :param platform: Platform such as ``linux/amd64``.
        :returns: ``(manifest digest, manifest)``; the digest is the
            SHA-256 of the raw manifest bytes.
        :raises OciError: When the image is not in the registry, the
            platform has no variant, the answer is not valid JSON, a
            digest does not match, or the registry cannot be reached.
        """
        _digest, _raw, manifest = self._resolve_raw(platform)
        return _digest, manifest

    def _resolve_raw(self, platform: str) -> tuple[str, bytes, dict[str, Any]]:
        """Fetch the manifest of one platform with its raw bytes.

        :param platform: Platform such as ``linux/amd64``.
        :returns: ``(manifest digest, raw manifest bytes, manifest)``.
        :raises OciError: Same as :meth:`resolve`.
        """
        url = f"{self._base}/manifests/{self._reference.reference}"
        raw = self._read(url, accept=INDEX_MEDIA_TYPES + MANIFEST_MEDIA_TYPES)
        actual = None
        if self._reference.digest is not None:
            actual = self._check_digest(raw, self._reference.digest)
        doc = self._parse_json(raw)
        if isinstance(doc.get("manifests"), list):
            os_name, _, arch = platform.partition("/")
            for entry in doc["manifests"]:
                if not isinstance(entry, dict):
                    raise OciError(f"Unexpected manifest for {self._reference}.")
                entry_digest = self._require_str(entry, "digest")
                self._require_str(entry, "mediaType")
                entry_platform = entry.get("platform", {})
                if (
                    entry_platform.get("os") == os_name
                    and entry_platform.get("architecture") == arch
                ):
                    entry_raw, entry_doc = self._fetch_manifest_raw(entry_digest)
                    return _digest_of(entry_raw), entry_raw, entry_doc
            raise OciError(f"Image {self._reference} has no variant for {platform}.")
        return actual or _digest_of(raw), raw, doc

    def pull(self, cache: BlobCache, platform: str | None = None) -> PulledImage:
        """Pull the image into the blob cache.

        The manifest is resolved first. Zstd layers are rejected before
        any blob download. The manifest, config, and layer blobs land in
        the cache unless it already holds them.

        :param cache: Cache that receives the manifest, config, and
            layer blobs.
        :param platform: Platform to pull; defaults to the host platform.
        :returns: Description of the pulled image.
        :raises OciError: When the image is not found, access is
            denied, a layer is zstd-compressed, a digest does not match,
            the manifest or config is not valid, or the registry cannot
            be reached.
        """
        if platform is None:
            platform = host_platform()
        manifest_digest, raw, manifest = self._resolve_raw(platform)
        config_digest, layer_digests, layer_media_types = _parse_manifest(
            manifest, str(self._reference)
        )
        if not cache.has(manifest_digest):
            cache.add_stream(manifest_digest, io.BytesIO(raw))
        self._fetch_blob(cache, config_digest)
        config = self._read_json(cache.path(config_digest), "config")
        for digest in layer_digests:
            self._fetch_blob(cache, digest)
        return PulledImage(
            reference=self._reference,
            manifest_digest=manifest_digest,
            platform=platform,
            config_digest=config_digest,
            config=config,
            layer_digests=layer_digests,
            layer_media_types=layer_media_types,
        )

    def _fetch_manifest_raw(self, digest: str) -> tuple[bytes, dict[str, Any]]:
        url = f"{self._base}/manifests/{digest}"
        raw = self._read(url, accept=MANIFEST_MEDIA_TYPES)
        self._check_digest(raw, digest)
        return raw, self._parse_json(raw)

    def _check_digest(self, raw: bytes, digest: str) -> str:
        """Check raw bytes against a ``sha256:`` digest.

        :param raw: Document bytes to check.
        :param digest: Digest the bytes must have.
        :returns: The computed digest of ``raw``.
        :raises OciError: When the digest does not match.
        """
        actual = _digest_of(raw)
        if actual != digest:
            raise OciError(f"Digest mismatch for {digest}")
        return actual

    def _require_str(self, document: dict[str, Any], key: str) -> str:
        """Read one manifest field that must be a non-empty string.

        :param document: Manifest, index entry, config, or layer entry.
        :param key: Field name, for example ``digest``.
        :returns: The field value.
        :raises OciError: When the field is missing, not a string, or
            empty.
        """
        value = document.get(key)
        if not isinstance(value, str) or not value:
            raise OciError(f"Unexpected manifest for {self._reference}.")
        return value

    def _fetch_blob(self, cache: BlobCache, digest: str) -> None:
        if cache.has(digest):
            logger.debug("Blob %s is already in the cache", digest)
            return
        url = f"{self._base}/blobs/{digest}"
        try:
            with self._open(url, blob=digest) as response:
                expected = _content_length(
                    response.headers.get("Content-Length"),
                    self._reference.registry,
                    digest,
                )
                stream = _VerifiedStream(response, expected)
                cache.add_stream(digest, stream)
        except (http.client.HTTPException, OSError) as error:
            raise OciError(
                f"Cannot reach {self._reference.registry}: "
                f"the download of blob {digest} broke off"
            ) from error

    def _read(self, url: str, accept: tuple[str, ...], what: str = "manifest") -> bytes:
        """Read the body of one URL.

        :param url: URL to open.
        :param accept: Media types for the ``Accept`` header.
        :param what: Name of the document, used in the error message.
        :returns: The response body.
        :raises OciError: When the download breaks off or cannot be
            reached.
        """
        try:
            with self._open(url, accept=accept) as response:
                return response.read()
        except (http.client.HTTPException, OSError) as error:
            raise OciError(
                f"Cannot reach {self._reference.registry}: "
                f"the download of the {what} broke off"
            ) from error

    def _open(
        self, url: str, accept: tuple[str, ...] = (), *, blob: str | None = None
    ) -> Any:
        """Open ``url`` and handle bearer-token challenges.

        A 401 without a token fetches a token from the challenge realm
        and repeats the request. A 401 with a token fetches a new token
        once (registries expire tokens) and repeats the request. A 403
        is never retried.

        :param url: URL to open.
        :param accept: Media types for the ``Accept`` header.
        :param blob: Digest of the blob when the URL is a blob request;
            it names the blob in the 404 message.
        :returns: A binary response object; the caller closes it.
        :raises OciError: On HTTP errors, a denied access, or network
            failures; the message names the image reference or registry.
        """
        refreshed = False
        for attempt in range(3):
            request = urllib.request.Request(url)
            if accept:
                request.add_header("Accept", ", ".join(accept))
            had_token = self._token is not None
            if self._token:
                request.add_header("Authorization", f"Bearer {self._token}")
            try:
                return self._opener.open(request, timeout=self._timeout)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    if blob is not None:
                        raise OciError(
                            f"Blob {blob} of {self._reference} "
                            "was not found in the registry."
                        ) from error
                    raise OciError(
                        f"Image {self._reference} was not found in the registry."
                    ) from error
                if error.code == 403:
                    raise OciError(
                        f"Access to {self._reference} was denied. "
                        "Only public images are supported."
                    ) from error
                if error.code == 401:
                    if attempt >= 2 or (had_token and refreshed):
                        raise OciError(
                            f"Access to {self._reference} was denied. "
                            "Only public images are supported."
                        ) from error
                    if had_token:
                        refreshed = True
                    self._authenticate(error.headers.get("WWW-Authenticate", ""))
                    continue
                raise OciError(
                    f"Cannot reach {self._reference.registry}: "
                    f"HTTP {error.code} {error.reason}"
                ) from error
            except (OSError, TimeoutError) as error:
                reason = getattr(error, "reason", error)
                raise OciError(
                    f"Cannot reach {self._reference.registry}: {reason}"
                ) from error
        raise OciError(
            f"Access to {self._reference} was denied. Only public images are supported."
        )

    def _authenticate(self, challenge: str) -> None:
        """Fetch a bearer token from the challenge realm.

        :param challenge: Value of the ``WWW-Authenticate`` header.
        :raises OciError: When the challenge is not understood, the
            token endpoint cannot be reached, or no token is granted.
        """
        params = dict(_TOKEN_PARAMS.findall(challenge))
        realm = params.get("realm")
        if not realm:
            raise OciError(
                f"Cannot reach {self._reference.registry}: "
                "the registry sent an unsupported authentication challenge"
            )
        query = {
            "service": params.get("service", ""),
            "scope": params.get(
                "scope", f"repository:{self._reference.repository}:pull"
            ),
        }
        url = f"{realm}?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(url)
        auth = self._credentials.token_request_auth(self._reference.registry)
        if auth:
            request.add_header("Authorization", auth)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                body = json.load(response)
        except json.JSONDecodeError as error:
            raise OciError(
                f"Cannot reach {self._reference.registry}: "
                "the token endpoint sent no JSON answer"
            ) from error
        except (OSError, TimeoutError) as error:
            reason = getattr(error, "reason", error)
            raise OciError(
                f"Cannot reach {self._reference.registry}: {reason}"
            ) from error
        token = body.get("token") or body.get("access_token")
        if not token:
            raise OciError(
                f"Access to {self._reference} was denied. "
                "Only public images are supported."
            )
        logger.debug("Got a bearer token for %s", self._reference.registry)
        self._token = token

    def _parse_json(self, raw: bytes) -> dict[str, Any]:
        try:
            document = json.loads(raw)
        except json.JSONDecodeError as error:
            raise OciError(f"Unexpected manifest for {self._reference}.") from error
        if not isinstance(document, dict):
            raise OciError(f"Unexpected manifest for {self._reference}.")
        return document

    def _read_json(self, path: Path, what: str) -> dict[str, Any]:
        try:
            document = json.loads(path.read_bytes())
        except (json.JSONDecodeError, OSError) as error:
            raise OciError(f"Unexpected {what} for {self._reference}.") from error
        if not isinstance(document, dict):
            raise OciError(f"Unexpected {what} for {self._reference}.")
        return document
