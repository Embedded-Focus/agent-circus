"""Tests for the [image] base config key."""

from __future__ import annotations

from typing import Any

import pytest

from agent_circus.config import DEFAULT_BASE_IMAGE, parse_config
from agent_circus.exceptions import ConfigurationError


def test_image_base_defaults_to_the_published_base() -> None:
    config = parse_config({})
    assert config.image.base == "ghcr.io/embedded-focus/agent-circus-base:1"
    assert config.image.base == DEFAULT_BASE_IMAGE


def test_image_base_reads_a_valid_value_from_the_config() -> None:
    config = parse_config(
        {"image": {"base": "ghcr.io/embedded-focus/agent-circus-base:1.0.0-rc.2"}}
    )
    assert config.image.base == "ghcr.io/embedded-focus/agent-circus-base:1.0.0-rc.2"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        5,
        None,
    ],
)
def test_image_base_rejects_invalid_values(raw: Any) -> None:
    with pytest.raises(
        ConfigurationError, match=r"image\.base must be a non-empty string"
    ):
        parse_config({"image": {"base": raw}})


@pytest.mark.parametrize(
    "raw",
    [
        "UPPER/case:1",
        "ghcr.io/embedded-focus/agent-circus-base@sha256:nothex",
    ],
)
def test_image_base_rejects_invalid_references(raw: str) -> None:
    with pytest.raises(ConfigurationError, match=r"image\.base: "):
        parse_config({"image": {"base": raw}})
