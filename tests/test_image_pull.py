"""CLI tests for ``agent-circus image pull``.

The tests stub ``agent_circus.cli.obtain_base`` and isolate the XDG
paths, so they run without the network and without msb.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.base_image import PullPolicy, StoredBase
from agent_circus.cli import app
from agent_circus.exceptions import BaseChangeDeclined, OciError
from agent_circus.oci.platform import host_platform
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import PulledImage
from agent_circus.oci.state import (
    BaseImageState,
    default_state_path,
    parse_image_api,
    save_base_state,
)

runner = CliRunner()

REFERENCE = "ghcr.io/embedded-focus/agent-circus-base:1"
OLD_DIGEST = "sha256:" + "a" * 64
NEW_DIGEST = "sha256:" + "b" * 64


def _stored_base(digest: str) -> StoredBase:
    """Build a StoredBase that carries one manifest digest."""
    image = PulledImage(
        reference=parse_reference(REFERENCE),
        manifest_digest=digest,
        platform=host_platform(),
        config_digest="sha256:" + "c" * 64,
        config={},
        layer_digests=(),
        layer_media_types=(),
    )
    return StoredBase(image=image, image_api=parse_image_api("1.4.2"), pulled=True)


def _write_state(tmp_path: Path, reference: str, digest: str) -> None:
    """Write a base state file that names the reference and digest."""
    save_base_state(
        default_state_path(),
        BaseImageState(
            reference=reference,
            manifest_digest=digest,
            platform=host_platform(),
            image_api="1.4.2",
            pulled_at="2026-12-12T00:00:00Z",
        ),
    )


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate HOME and the XDG state and cache folders below tmp_path."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "ws").mkdir()
    return tmp_path


@pytest.fixture
def pulls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub ``obtain_base`` in the CLI and record every call.

    The stub behaves like the real function on a major change, but only
    when the test sets ``major_change``: it then calls the
    ``confirm_major_change`` callback and raises
    :class:`BaseChangeDeclined` when the callback answers no. The test
    sets ``result`` (a StoredBase or an exception) and reads ``policy``,
    ``confirm`` (the callback), and ``asked``.
    """
    recorded: dict[str, Any] = {"result": None, "asked": [], "major_change": False}

    def fake_obtain(
        reference: str,
        cache: object,
        state_path: Path,
        policy: PullPolicy,
        **kwargs: Any,
    ) -> StoredBase:
        recorded["policy"] = policy
        confirm = kwargs.get("confirm_major_change")
        recorded["confirm"] = confirm
        result = recorded["result"]
        if isinstance(result, Exception):
            raise result
        if (
            recorded["major_change"]
            and confirm is not None
            and not confirm("1.0.0", "2.0.0")
        ):
            recorded["asked"].append(("1.0.0", "2.0.0"))
            raise BaseChangeDeclined(
                "The base image changes from image-api 1.0.0 to 2.0.0."
            )
        assert isinstance(result, StoredBase)
        return result

    monkeypatch.setattr(cli_module, "obtain_base", fake_obtain)
    return recorded


def test_image_pull_reports_up_to_date_for_same_digest(
    xdg: Path, pulls: dict[str, Any]
) -> None:
    _write_state(xdg, REFERENCE, OLD_DIGEST)
    pulls["result"] = _stored_base(OLD_DIGEST)
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 0
    assert f"The base image {REFERENCE} is up to date" in result.output
    assert OLD_DIGEST.removeprefix("sha256:")[:12] in result.output
    assert "Stored the new base image" not in result.output


def test_image_pull_reports_new_base_for_new_digest(
    xdg: Path, pulls: dict[str, Any]
) -> None:
    _write_state(xdg, REFERENCE, OLD_DIGEST)
    pulls["result"] = _stored_base(NEW_DIGEST)
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 0
    assert f"Stored the new base image {REFERENCE}" in result.output
    assert NEW_DIGEST.removeprefix("sha256:")[:12] in result.output
    assert "Existing sandboxes keep their old image" in result.output


def test_image_pull_reports_new_base_when_state_names_other_reference(
    xdg: Path, pulls: dict[str, Any]
) -> None:
    _write_state(xdg, "ghcr.io/example/other-base:9", OLD_DIGEST)
    pulls["result"] = _stored_base(OLD_DIGEST)
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 0
    assert f"Stored the new base image {REFERENCE}" in result.output


def test_image_pull_uses_always_policy(xdg: Path, pulls: dict[str, Any]) -> None:
    pulls["result"] = _stored_base(NEW_DIGEST)
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 0
    assert pulls["policy"] is PullPolicy.ALWAYS


def test_image_pull_yes_accepts_major_change(xdg: Path, pulls: dict[str, Any]) -> None:
    pulls["major_change"] = True
    pulls["result"] = _stored_base(NEW_DIGEST)
    result = runner.invoke(app, ["image", "pull", "--yes", "-w", str(xdg / "ws")])
    assert result.exit_code == 0
    assert pulls["asked"] == []
    assert pulls["confirm"] is not None and pulls["confirm"]("1.0.0", "2.0.0")
    assert "Stored the new base image" in result.output


def test_image_pull_without_terminal_declines_major_change_and_exits_1(
    xdg: Path, pulls: dict[str, Any]
) -> None:
    pulls["major_change"] = True
    pulls["result"] = _stored_base(NEW_DIGEST)
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 1
    assert pulls["asked"] == [("1.0.0", "2.0.0")]
    assert (
        "Error: the base image changes to a new major version. Run "
        "'agent-circus image pull --yes' to accept it." in result.output
    )


def test_image_pull_reports_registry_error_and_exits_1(
    xdg: Path, pulls: dict[str, Any]
) -> None:
    pulls["result"] = OciError("the registry is unreachable")
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 1
    assert "Error: the registry is unreachable" in result.output


def test_image_pull_needs_no_msb_binary(
    xdg: Path, pulls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_resolve(binary: object) -> Path:
        raise AssertionError("image pull must not resolve an msb binary")

    monkeypatch.setattr(cli_module, "resolve_msb_binary", fail_resolve)
    pulls["result"] = _stored_base(NEW_DIGEST)
    result = runner.invoke(app, ["image", "pull", "-w", str(xdg / "ws")])
    assert result.exit_code == 0
    assert "Stored the new base image" in result.output
