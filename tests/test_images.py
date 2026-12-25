"""Tests for the msb image list parsers."""

from __future__ import annotations

import json

import pytest

from agent_circus.exceptions import ConfigurationError
from agent_circus.images import (
    LEGACY_IMAGE_TAG,
    ImageEntry,
    is_legacy_agent_image,
    parse_image_entries,
    parse_image_list_output,
)


def test_is_legacy_agent_image_still_recognizes_2x_tags() -> None:
    """The 2.0.0 tag and derived 2.x agent tags stay recognized, so
    ``image prune --legacy`` can remove them."""
    assert is_legacy_agent_image("docker.io/library/msb-agents:26")
    assert is_legacy_agent_image("docker.io/library/msb-agents:26-0123456789ab")
    assert not is_legacy_agent_image("localhost/agent-circus:0123456789ab")
    assert not is_legacy_agent_image("node:26")
    assert not is_legacy_agent_image("docker.io/library/msb-agents:27-0123456789ab")
    assert LEGACY_IMAGE_TAG == "docker.io/library/msb-agents:26"


def test_parse_image_entries_reads_sizes_and_skips_bad_entries() -> None:
    output = json.dumps(
        [
            {
                "reference": "localhost/agent-circus:aaaaaaaaaaaa",
                "size_bytes": 1503238553,
            },
            {"reference": "localhost/agent-circus:bbbbbbbbbbbb", "size_bytes": "big"},
            {"reference": "localhost/agent-circus:cccccccccccc"},
            {"reference": "", "size_bytes": 5},
            {"reference": 42, "size_bytes": 5},
            "junk",
            {"reference": "docker.io/library/msb-agents:26", "size_bytes": True},
        ]
    )
    assert parse_image_entries(output) == [
        ImageEntry(
            reference="localhost/agent-circus:aaaaaaaaaaaa", size_bytes=1503238553
        ),
        ImageEntry(reference="localhost/agent-circus:bbbbbbbbbbbb", size_bytes=None),
        ImageEntry(reference="localhost/agent-circus:cccccccccccc", size_bytes=None),
        ImageEntry(reference="docker.io/library/msb-agents:26", size_bytes=None),
    ]


def test_parse_image_list_output_returns_references() -> None:
    output = json.dumps(
        [
            {"reference": "a:1", "size_bytes": 10},
            {"reference": "b:2"},
        ]
    )
    assert parse_image_list_output(output) == ["a:1", "b:2"]


@pytest.mark.parametrize("output", ["not json", '{"reference": "a:1"}'])
def test_parse_image_entries_rejects_invalid_output(output: str) -> None:
    with pytest.raises(ConfigurationError):
        parse_image_entries(output)
    with pytest.raises(ConfigurationError):
        parse_image_list_output(output)
