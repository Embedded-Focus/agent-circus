"""Tests for the image tag derived from the Dockerfile."""

import hashlib
from pathlib import Path

import pytest

from agent_circus.config import ImageConfig
from agent_circus.exceptions import ConfigurationError
from agent_circus.images import (
    bundled_dockerfile_path,
    derive_image_tag,
    image_dockerfile_path,
    resolve_image_tag,
)


def test_derive_image_tag_uses_repository_prefix_and_hash(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    content = b"FROM docker.io/library/node:26-slim\n"
    dockerfile.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    assert derive_image_tag(dockerfile) == (
        f"docker.io/library/msb-agents:26-{digest[:12]}"
    )


def test_derive_image_tag_changes_with_dockerfile_content(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.write_bytes(b"FROM docker.io/library/node:26-slim\n")
    second.write_bytes(b"FROM docker.io/library/node:26-slim\nRUN true\n")
    assert derive_image_tag(first) != derive_image_tag(second)


def test_derive_image_tag_raises_configuration_error_for_missing_file(tmp_path):
    with pytest.raises(ConfigurationError, match="Cannot read the Dockerfile"):
        derive_image_tag(tmp_path / "missing" / "Dockerfile")


def test_resolve_image_tag_prefers_flag_then_config_then_derived(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_bytes(b"FROM x\n")
    assert resolve_image_tag(ImageConfig(), tag="flag:1") == "flag:1"
    assert resolve_image_tag(ImageConfig(tag="cfg:2")) == "cfg:2"
    flag_wins_over_config = resolve_image_tag(
        ImageConfig(tag="cfg:2"), tag="flag:1", dockerfile=dockerfile
    )
    assert flag_wins_over_config == "flag:1"


def test_resolve_image_tag_uses_dockerfile_flag_for_hash(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_bytes(b"FROM custom\n")
    assert resolve_image_tag(ImageConfig(), dockerfile=dockerfile) == (
        derive_image_tag(dockerfile)
    )
    assert resolve_image_tag(ImageConfig(dockerfile=str(dockerfile))) == (
        derive_image_tag(dockerfile)
    )


def test_image_dockerfile_path_prefers_flag_then_config_then_bundled(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    assert image_dockerfile_path(ImageConfig(), dockerfile) == dockerfile
    assert image_dockerfile_path(ImageConfig(dockerfile=str(dockerfile))) == dockerfile
    assert image_dockerfile_path(ImageConfig()) == Path(bundled_dockerfile_path())
