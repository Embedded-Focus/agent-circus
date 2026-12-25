"""Tests for the base image state file and image-api version helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci.state import (
    ImageApiVersion,
    default_state_path,
    image_api_of,
    image_api_supported,
    load_base_state,
    parse_image_api,
    save_base_state,
)

DIGEST = "sha256:" + "ab" * 32


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", ImageApiVersion(1, 0, 0)),
        ("1.4", ImageApiVersion(1, 4, 0)),
        ("1.4.2", ImageApiVersion(1, 4, 2)),
        ("0.0", ImageApiVersion(0, 0, 0)),
        ("1.0.0-rc.1", ImageApiVersion(1, 0, 0, "rc.1")),
        ("0.0.0-dev", ImageApiVersion(0, 0, 0, "dev")),
        ("2-rc.10", ImageApiVersion(2, 0, 0, "rc.10")),
    ],
)
def test_parse_image_api_accepts_short_forms(
    text: str, expected: ImageApiVersion
) -> None:
    assert parse_image_api(text) == expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (ImageApiVersion(1, 0, 0), "1.0.0"),
        (ImageApiVersion(1, 4, 2), "1.4.2"),
        (ImageApiVersion(1, 0, 0, "rc.1"), "1.0.0-rc.1"),
        (ImageApiVersion(2, 0, 0, "dev"), "2.0.0-dev"),
    ],
)
def test_image_api_version_str_is_plain_text(
    version: ImageApiVersion, expected: str
) -> None:
    assert str(version) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "abc",
        "1.x",
        "-1",
        "1.-2",
        "+1",
        "1.2.3.4",
        " 1",
        "1 ",
        "1..2",
        "01",
        "²",
        "1.0.0-rc.0",
        "1.0.0-rc",
        "1.0.0-beta",
        "1.0.0-rc.1.2",
    ],
)
def test_parse_image_api_rejects_invalid_text(text: str) -> None:
    with pytest.raises(OciError, match="Invalid image-api version"):
        parse_image_api(text)


@pytest.mark.parametrize(
    ("version", "minimum", "expected"),
    [
        ("1.4.2", "1.3.0", True),
        ("1.3.0", "1.3.0", True),
        ("1.3.9", "1.4.0", False),
        ("1.3.0", "1.3.2", False),
        ("2.0.0", "1.9.9", False),
        ("0.9.9", "1.0.0", False),
    ],
)
def test_image_api_supported_requires_same_major_and_minimum(
    version: str, minimum: str, expected: bool
) -> None:
    assert (
        image_api_supported(parse_image_api(version), parse_image_api(minimum))
        is expected
    )


def test_image_api_of_reads_label_or_returns_none() -> None:
    config = {"config": {"Labels": {"io.agent-circus.image-api": "1.4.2"}}}
    assert image_api_of(config) == ImageApiVersion(1, 4, 2)
    assert image_api_of({"config": {"Labels": {}}}) is None
    assert image_api_of({"config": {}}) is None
    assert image_api_of({}) is None


def test_image_api_of_reads_release_candidate_label() -> None:
    config = {"config": {"Labels": {"io.agent-circus.image-api": "1.0.0-rc.1"}}}
    assert image_api_of(config) == ImageApiVersion(1, 0, 0, "rc.1")


def test_image_api_supported_ignores_the_prerelease_suffix() -> None:
    assert image_api_supported(parse_image_api("1.0.0-rc.1"), parse_image_api("1.0.0"))
    assert image_api_supported(parse_image_api("1.0.0"), parse_image_api("1.0.0-dev"))


def test_image_api_of_rejects_malformed_label() -> None:
    with pytest.raises(OciError, match="Invalid image-api version"):
        image_api_of({"config": {"Labels": {"io.agent-circus.image-api": "x"}}})


def _state_json() -> dict[str, object]:
    return {
        "version": 1,
        "base": {
            "reference": "ghcr.io/example/base:1",
            "manifest_digest": DIGEST,
            "platform": "linux/amd64",
            "image_api": "1.4.2",
            "pulled_at": "2026-12-06T00:00:00Z",
        },
    }


def test_save_then_load_round_trips_state(tmp_path: Path) -> None:
    from agent_circus.oci.state import BaseImageState

    state = BaseImageState(
        reference="ghcr.io/example/base:1",
        manifest_digest=DIGEST,
        platform="linux/amd64",
        image_api="1.4.2",
        pulled_at="2026-12-06T00:00:00Z",
    )
    path = tmp_path / "state" / "image-state.json"
    save_base_state(path, state)
    assert load_base_state(path) == state
    with path.open() as stream:
        assert json.load(stream) == _state_json()


@pytest.mark.parametrize(
    "content",
    [
        None,
        "not json",
        '{"version": 2, "base": {}}',
        '{"base": {}}',
        '{"version": 1}',
        '{"version": 1, "base": {"reference": "r"}}',
        json.dumps(
            {
                "version": 1,
                "base": {
                    "reference": "ghcr.io/example/base:1",
                    "manifest_digest": "not-a-digest",
                    "platform": "linux/amd64",
                    "image_api": "1.4.2",
                    "pulled_at": "2026-12-06T00:00:00Z",
                },
            }
        ),
        json.dumps(
            {
                "version": 1,
                "base": {
                    "reference": "ghcr.io/example/base:1",
                    "manifest_digest": DIGEST,
                    "platform": 4,
                    "image_api": "1.4.2",
                    "pulled_at": "2026-12-06T00:00:00Z",
                },
            }
        ),
    ],
)
def test_load_base_state_returns_none_for_broken_file(
    tmp_path: Path, content: str | None
) -> None:
    path = tmp_path / "image-state.json"
    if content is not None:
        path.write_text(content)
    assert load_base_state(path) is None


def test_save_base_state_reports_unwritable_path_and_leaves_no_temp(
    tmp_path: Path,
) -> None:
    from agent_circus.exceptions import OciError
    from agent_circus.oci.state import BaseImageState, save_base_state

    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder")
    state = BaseImageState(
        reference="ghcr.io/example/base:1",
        manifest_digest=DIGEST,
        platform="linux/amd64",
        image_api="1.4.2",
        pulled_at="2026-12-06T00:00:00Z",
    )
    with pytest.raises(OciError, match="Cannot write the image state file"):
        save_base_state(blocker / "image-state.json", state)
    assert list(tmp_path.iterdir()) == [blocker]
    assert list(tmp_path.rglob(".tmp-*")) == []


def test_default_state_path_ignores_relative_xdg_state_home() -> None:
    environ = {"XDG_STATE_HOME": "relative/state", "HOME": "/home/u"}
    assert default_state_path(environ) == Path(
        "/home/u/.local/state/agent-circus/image-state.json"
    )


def test_default_state_path_uses_absolute_xdg_state_home() -> None:
    environ = {"XDG_STATE_HOME": "/xdg/state", "HOME": "/home/u"}
    assert default_state_path(environ) == Path(
        "/xdg/state/agent-circus/image-state.json"
    )
