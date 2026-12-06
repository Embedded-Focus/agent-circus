"""Tests for the image tag derived from the Dockerfile."""

import hashlib
import json
from pathlib import Path

import pytest

from agent_circus.config import LEGACY_IMAGE_TAG, ImageConfig
from agent_circus.exceptions import ConfigurationError
from agent_circus.images import (
    build_image_remove_args,
    bundled_dockerfile_path,
    derive_image_tag,
    image_dockerfile_path,
    outdated_agent_images,
    parse_image_list_output,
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
    assert resolve_image_tag(ImageConfig(), tmp_path, tag="flag:1") == "flag:1"
    assert resolve_image_tag(ImageConfig(tag="cfg:2"), tmp_path) == "cfg:2"
    flag_wins_over_config = resolve_image_tag(
        ImageConfig(tag="cfg:2"), tmp_path, tag="flag:1", dockerfile=dockerfile
    )
    assert flag_wins_over_config == "flag:1"


def test_resolve_image_tag_uses_dockerfile_flag_for_hash(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_bytes(b"FROM custom\n")
    assert resolve_image_tag(ImageConfig(), tmp_path, dockerfile=dockerfile) == (
        derive_image_tag(dockerfile)
    )
    assert resolve_image_tag(ImageConfig(dockerfile=str(dockerfile)), tmp_path) == (
        derive_image_tag(dockerfile)
    )


def test_image_dockerfile_path_prefers_flag_then_config_then_bundled(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    assert image_dockerfile_path(ImageConfig(), tmp_path, dockerfile) == dockerfile
    assert (
        image_dockerfile_path(ImageConfig(dockerfile=str(dockerfile)), tmp_path)
        == dockerfile
    )
    assert image_dockerfile_path(ImageConfig(), tmp_path) == Path(
        bundled_dockerfile_path()
    )


def test_image_dockerfile_path_resolves_config_path_against_workspace(tmp_path):
    config = ImageConfig(dockerfile="docker/Dockerfile")
    assert image_dockerfile_path(config, tmp_path) == tmp_path / "docker" / "Dockerfile"


def test_build_image_remove_args_never_forces():
    args = build_image_remove_args(LEGACY_IMAGE_TAG)
    assert args == ["image", "remove", LEGACY_IMAGE_TAG]
    assert "-f" not in args
    assert "--force" not in args


def test_outdated_agent_images_selects_legacy_and_derived_tags():
    current = derive_image_tag(bundled_dockerfile_path())
    old_derived = "docker.io/library/msb-agents:26-0123456789ab"
    assert outdated_agent_images(
        [LEGACY_IMAGE_TAG, old_derived, current, LEGACY_IMAGE_TAG], current
    ) == [LEGACY_IMAGE_TAG, old_derived]


def test_outdated_agent_images_keeps_current_and_foreign_tags():
    current = derive_image_tag(bundled_dockerfile_path())
    references = [
        current,
        "node:26",
        "docker.io/library/msb-agents:26-custom",
        "docker.io/library/msb-agents:27-0123456789ab",
    ]
    assert outdated_agent_images(references, current) == []


def test_parse_image_list_output_returns_references():
    output = json.dumps(
        [
            {"reference": "a:1", "digest": "sha256:x"},
            {"reference": "b:2"},
            {"digest": "sha256:no-reference"},
            "not-a-table",
        ]
    )
    assert parse_image_list_output(output) == ["a:1", "b:2"]


def test_parse_image_list_output_rejects_invalid_json():
    with pytest.raises(ConfigurationError, match="Cannot parse"):
        parse_image_list_output("not json")
    with pytest.raises(ConfigurationError, match="not a JSON array"):
        parse_image_list_output('{"reference": "a:1"}')
