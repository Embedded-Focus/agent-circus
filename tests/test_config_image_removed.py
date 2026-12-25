"""Tests for the removed 2.x ``[image]`` keys: each fails with a 3.0 hint."""

from __future__ import annotations

import pytest

from agent_circus.config import parse_config
from agent_circus.exceptions import ConfigurationError


def test_image_tag_key_fails_with_3_0_hint() -> None:
    with pytest.raises(
        ConfigurationError, match=r"image\.tag was removed in agent-circus 3\.0"
    ):
        parse_config({"image": {"tag": "example:1"}})


def test_image_dockerfile_key_fails_with_3_0_hint() -> None:
    with pytest.raises(
        ConfigurationError,
        match=r"image\.dockerfile was removed in agent-circus 3\.0",
    ):
        parse_config({"image": {"dockerfile": "Dockerfile.msb-agents"}})


def test_image_platform_key_fails_with_3_0_hint() -> None:
    with pytest.raises(
        ConfigurationError, match=r"image\.platform was removed in agent-circus 3\.0"
    ):
        parse_config({"image": {"platform": "linux/arm64"}})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("tag", ""),
        ("dockerfile", 5),
        ("platform", None),
    ],
)
def test_removed_image_key_fails_regardless_of_value(key: str, value: object) -> None:
    with pytest.raises(ConfigurationError, match=r"was removed in agent-circus 3\.0"):
        parse_config({"image": {key: value}})
