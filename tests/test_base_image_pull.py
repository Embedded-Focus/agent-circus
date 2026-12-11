"""Tests for the pull policies and the major-change question."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from oci_helpers import FakeRegistry, add_image_with_label, make_client

from agent_circus.base_image import PullPolicy, obtain_base
from agent_circus.exceptions import BaseChangeDeclined, OciError
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.state import BaseImageState, default_state_path, save_base_state


def _environ(tmp_path: Path) -> dict[str, str]:
    return {"XDG_STATE_HOME": str(tmp_path / "state")}


def _state_path(tmp_path: Path) -> Path:
    return default_state_path(_environ(tmp_path))


def _write_state(tmp_path: Path, reference: str, digest: str, image_api: str) -> None:
    save_base_state(
        _state_path(tmp_path),
        BaseImageState(
            reference=reference,
            manifest_digest=digest,
            platform="linux/amd64",
            image_api=image_api,
            pulled_at="2026-12-11T00:00:00Z",
        ),
    )


def _pull(
    oci_registry: FakeRegistry,
    tmp_path: Path,
    reference: str,
    **kwargs: Any,
):
    cache = BlobCache(tmp_path / "blobs")
    return cache, obtain_base(
        reference,
        cache,
        _state_path(tmp_path),
        PullPolicy.MISSING,
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
        **kwargs,
    )


def _ensure_supported_major(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_circus import base_image
    from agent_circus.oci.state import parse_image_api

    monkeypatch.setattr(base_image, "MIN_IMAGE_API", parse_image_api("2.0.0"))


def test_obtain_base_never_uses_stored_base_without_network(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache, first = _pull(oci_registry, tmp_path, reference)
    assert first.pulled is True
    # Stop the server: NEVER must answer from the store alone.
    oci_registry.host = "stopped:0"
    base = obtain_base(
        reference,
        cache,
        _state_path(tmp_path),
        PullPolicy.NEVER,
        platform="linux/amd64",
    )
    assert base is not None
    assert base.pulled is False


def test_obtain_base_never_fails_without_stored_base(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache = BlobCache(tmp_path / "blobs")
    with pytest.raises(OciError, match=r"--pull=never"):
        obtain_base(
            reference,
            cache,
            _state_path(tmp_path),
            PullPolicy.NEVER,
            platform="linux/amd64",
            client_factory=lambda ref: make_client(oci_registry),
        )


def test_obtain_base_missing_pulls_only_without_stored_base(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache, first = _pull(oci_registry, tmp_path, reference)
    assert first.pulled is True
    requests_before = oci_registry.manifest_requests
    second = obtain_base(
        reference,
        cache,
        _state_path(tmp_path),
        PullPolicy.MISSING,
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
    )
    assert second.pulled is False
    assert oci_registry.manifest_requests == requests_before


def test_obtain_base_always_pulls_with_stored_base(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache, _first = _pull(oci_registry, tmp_path, reference)
    requests_before = oci_registry.manifest_requests
    second = obtain_base(
        reference,
        cache,
        _state_path(tmp_path),
        PullPolicy.ALWAYS,
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
    )
    assert second.pulled is True
    assert oci_registry.manifest_requests > requests_before


def test_obtain_base_asks_on_major_change_and_saves_on_yes(
    oci_registry: FakeRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_supported_major(monkeypatch)
    digest = add_image_with_label(oci_registry, "2.0.0")
    reference = f"{oci_registry.host}/test/app:1"
    _write_state(tmp_path, reference, "sha256:" + "aa" * 32, "1.0.0")
    asked: list[tuple[str, str]] = []

    def confirm(old: str, new: str) -> bool:
        asked.append((old, new))
        return True

    _cache, base = _pull(
        oci_registry, tmp_path, reference, confirm_major_change=confirm
    )
    assert asked == [("1.0.0", "2.0.0")]
    assert base.pulled is True
    state = json.loads(_state_path(tmp_path).read_text())["base"]
    assert state["manifest_digest"] == digest


def test_obtain_base_keeps_state_when_major_change_declined(
    oci_registry: FakeRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_supported_major(monkeypatch)
    add_image_with_label(oci_registry, "2.0.0")
    reference = f"{oci_registry.host}/test/app:1"
    old_digest = "sha256:" + "aa" * 32
    _write_state(tmp_path, reference, old_digest, "1.0.0")
    cache = BlobCache(tmp_path / "blobs")
    with pytest.raises(
        BaseChangeDeclined, match=r"changes from image-api 1\.0\.0 to 2\.0\.0"
    ):
        obtain_base(
            reference,
            cache,
            _state_path(tmp_path),
            PullPolicy.MISSING,
            platform="linux/amd64",
            client_factory=lambda ref: make_client(oci_registry),
            confirm_major_change=lambda old, new: False,
        )
    state = json.loads(_state_path(tmp_path).read_text())["base"]
    assert state["manifest_digest"] == old_digest


def test_obtain_base_does_not_ask_for_same_major(
    oci_registry: FakeRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = add_image_with_label(oci_registry, "1.1.0")
    reference = f"{oci_registry.host}/test/app:1"
    _write_state(tmp_path, reference, "sha256:" + "aa" * 32, "1.0.0")
    asked: list[tuple[str, str]] = []

    _cache, base = _pull(
        oci_registry,
        tmp_path,
        reference,
        confirm_major_change=lambda old, new: asked.append((old, new)) or True,
    )
    assert asked == []
    assert base.pulled is True
    state = json.loads(_state_path(tmp_path).read_text())["base"]
    assert state["manifest_digest"] == digest


def test_obtain_base_does_not_ask_without_old_state(
    oci_registry: FakeRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_supported_major(monkeypatch)
    add_image_with_label(oci_registry, "2.0.0")
    reference = f"{oci_registry.host}/test/app:1"
    asked: list[tuple[str, str]] = []

    _cache, base = _pull(
        oci_registry,
        tmp_path,
        reference,
        confirm_major_change=lambda old, new: asked.append((old, new)) or True,
    )
    assert asked == []
    assert base.pulled is True


def test_ensure_stored_base_still_works(
    oci_registry: FakeRegistry, tmp_path: Path
) -> None:
    from agent_circus.base_image import ensure_stored_base

    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    cache = BlobCache(tmp_path / "blobs")
    base = ensure_stored_base(
        reference,
        cache,
        _state_path(tmp_path),
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
        now=lambda: datetime.now(UTC),
    )
    assert base.pulled is True
