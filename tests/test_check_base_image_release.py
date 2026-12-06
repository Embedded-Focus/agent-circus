"""Tests for the base image release check maintainer script."""

import pytest
from check_base_image_release import (
    BaseVersion,
    ImageFacts,
    check_release,
    image_tags,
    main,
    parse_version,
)

NODE26 = ImageFacts(node_major="26", debian_codename="trixie")


def test_parse_version_accepts_final_and_release_candidate() -> None:
    assert parse_version("1.0.0") == BaseVersion(1, 0, 0, None)
    assert parse_version("base-v1.4.2") == BaseVersion(1, 4, 2, None)
    assert parse_version("1.0.0-rc.1") == BaseVersion(1, 0, 0, 1)
    assert parse_version("base-v2.3.4-rc.12") == BaseVersion(2, 3, 4, 12)


@pytest.mark.parametrize(
    "text", ["1.0", "v1.0.0", "1.0.0-beta.1", "01.0.0", "1.0.0-rc.0"]
)
def test_parse_version_rejects_invalid_text(text: str) -> None:
    with pytest.raises(ValueError, match="Invalid base version"):
        parse_version(text)


def test_image_tags_for_final_release() -> None:
    assert image_tags(BaseVersion(1, 4, 2, None)) == ["1", "1.4", "1.4.2"]


def test_image_tags_for_release_candidate() -> None:
    assert image_tags(BaseVersion(1, 0, 0, 1)) == ["1.0.0-rc.1"]


def test_check_release_passes_without_existing_major() -> None:
    errors = check_release(BaseVersion(1, 0, 0, None), NODE26, existing=None)
    assert errors == []


def test_check_release_rejects_version_that_is_not_newer() -> None:
    existing = (BaseVersion(1, 0, 2, None), NODE26)
    # Same version: not newer.
    errors = check_release(BaseVersion(1, 0, 2, None), NODE26, existing)
    assert errors and "not newer" in errors[0]
    # Older patch: not newer.
    errors = check_release(BaseVersion(1, 0, 1, None), NODE26, existing)
    assert errors and "not newer" in errors[0]
    # A release candidate of the same release sorts before the final release.
    errors = check_release(BaseVersion(1, 0, 0, 2), NODE26, existing)
    assert errors and "not newer" in errors[0]
    # A release candidate is newer than the release candidates of the same
    # release that were published before it.
    rc_existing = (BaseVersion(1, 0, 0, 2), NODE26)
    assert check_release(BaseVersion(1, 0, 0, None), NODE26, rc_existing) == []
    assert check_release(BaseVersion(1, 0, 0, 3), NODE26, rc_existing) == []


def test_check_release_rejects_changed_node_major() -> None:
    existing = (BaseVersion(1, 4, 2, None), NODE26)
    new_facts = ImageFacts(node_major="28", debian_codename="trixie")
    errors = check_release(BaseVersion(1, 5, 0, None), new_facts, existing)
    assert errors == [
        "Node.js major changed from 26 to 28. This needs a new major version (2.0.0)."
    ]


def test_check_release_rejects_changed_debian_codename() -> None:
    existing = (BaseVersion(1, 4, 2, None), NODE26)
    new_facts = ImageFacts(node_major="26", debian_codename="forky")
    errors = check_release(BaseVersion(1, 5, 0, None), new_facts, existing)
    assert errors == [
        "Debian changed from trixie to forky. This needs a new major version (2.0.0)."
    ]


def test_cli_version_strips_prefix(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A release tag is normalized to the plain version.
    assert main(["version", "base-v1.0.0"]) == 0
    assert capsys.readouterr().out.strip() == "1.0.0"
    # A plain version passes through unchanged.
    assert main(["version", "1.4.2"]) == 0
    assert capsys.readouterr().out.strip() == "1.4.2"
    # Invalid input exits 2 with a one-line message.
    assert main(["version", "v1.0.0"]) == 2
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_cli_check_exit_codes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # OK exits 0 and prints OK.
    assert main(["check", "1.0.0", "--facts", "26", "trixie"]) == 0
    assert capsys.readouterr().out.strip() == "OK"
    # A failing check exits 1 and prints the errors to stderr.
    assert (
        main(
            [
                "check",
                "1.0.0",
                "--facts",
                "26",
                "trixie",
                "--existing",
                "1.0.0",
                "26",
                "trixie",
            ]
        )
        == 1
    )
    assert "not newer" in capsys.readouterr().err
    # Invalid input exits 2 with a one-line message.
    assert main(["check", "1.0", "--facts", "26", "trixie"]) == 2
    assert len(capsys.readouterr().err.strip().splitlines()) == 1
