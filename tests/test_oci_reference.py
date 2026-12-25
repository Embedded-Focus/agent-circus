"""Tests for the OCI image reference parser."""

from __future__ import annotations

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci.reference import parse_reference

HEX64 = "ab" * 32


def test_parse_reference_splits_ghcr_reference() -> None:
    ref = parse_reference("ghcr.io/astral-sh/uv:0.13.12")
    assert ref.registry == "ghcr.io"
    assert ref.repository == "astral-sh/uv"
    assert ref.tag == "0.13.12"
    assert ref.digest is None
    assert ref.reference == "0.13.12"


def test_parse_reference_adds_docker_hub_defaults() -> None:
    ref = parse_reference("node:26-slim")
    assert ref.registry == "registry-1.docker.io"
    assert ref.repository == "library/node"
    assert ref.tag == "26-slim"


def test_parse_reference_defaults_tag_to_latest() -> None:
    ref = parse_reference("ghcr.io/a/b")
    assert ref.tag == "latest"
    assert ref.reference == "latest"


def test_parse_reference_accepts_registry_with_port() -> None:
    ref = parse_reference("localhost:5000/a/b:1")
    assert ref.registry == "localhost:5000"
    assert ref.repository == "a/b"
    assert ref.tag == "1"


def test_parse_reference_accepts_tag_and_digest() -> None:
    digest = f"sha256:{HEX64}"
    ref = parse_reference(f"ghcr.io/a/b:1@{digest}")
    assert ref.tag == "1"
    assert ref.digest == digest
    assert ref.reference == digest


@pytest.mark.parametrize(
    "text",
    [
        "docker.io/library/node:1",
        "index.docker.io/library/node:1",
    ],
)
def test_parse_reference_normalizes_docker_hub_aliases(text: str) -> None:
    assert parse_reference(text).registry == "registry-1.docker.io"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty"),
        ("ghcr.io/A/B", "lower case"),
        ("Ghcr.io/a/b", "lower case"),
        (f"ghcr.io/a/b@sha256:{'AB' * 32}", "digest"),
        ("ghcr.io/a/b@sha256:tooshort", "digest"),
        ("ghcr.io/a/b@notadigest", "digest"),
        ("ghcr.io//b", "empty part"),
        ("ghcr.io/a/", "empty part"),
        ("ghcr.io/a/b:", "tag is empty"),
        ("@sha256:" + HEX64, "empty"),
    ],
)
def test_parse_reference_rejects_invalid_text(text: str, reason: str) -> None:
    with pytest.raises(OciError, match="Invalid image reference"):
        parse_reference(text)
    # The message quotes the bad text.
    with pytest.raises(OciError, match=repr(text)):
        parse_reference(text)


@pytest.mark.parametrize(
    "text",
    [
        "ghcr.io/a/b:1",
        f"ghcr.io/a/b@sha256:{HEX64}",
        f"ghcr.io/a/b:1@sha256:{HEX64}",
        "registry-1.docker.io/library/node:26-slim",
        "localhost:5000/a/b:1",
    ],
)
def test_str_round_trips_reference(text: str) -> None:
    assert str(parse_reference(text)) == text
