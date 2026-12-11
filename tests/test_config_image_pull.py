"""Tests for the [image] pull policy config key."""

from __future__ import annotations

import pytest

from agent_circus.config import DEFAULT_PULL_POLICY, parse_config
from agent_circus.exceptions import ConfigurationError


def test_image_pull_defaults_to_missing() -> None:
    config = parse_config({})
    assert config.image.pull == "missing"
    assert config.image.pull == DEFAULT_PULL_POLICY


@pytest.mark.parametrize("policy", ["missing", "always", "never"])
def test_image_pull_accepts_each_policy(policy: str) -> None:
    config = parse_config({"image": {"pull": policy}})
    assert config.image.pull == policy


def test_image_pull_rejects_unknown_policy() -> None:
    with pytest.raises(
        ConfigurationError, match=r"image\.pull must be one of missing, always, never"
    ):
        parse_config({"image": {"pull": "sometimes"}})


def test_image_pull_rejects_wrong_type() -> None:
    with pytest.raises(
        ConfigurationError, match=r"image\.pull must be one of missing, always, never"
    ):
        parse_config({"image": {"pull": 5}})
