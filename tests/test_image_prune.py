"""Tests for ``image prune``: the execution and the CLI command."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from harness_helpers import FakeInvoker
from oci_helpers import sha256_hex
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.composite_index import (
    CompositeEntry,
    default_composite_index_path,
    load_composite_index,
    record_composite,
)
from agent_circus.harness_installer import harness_installer_lock_path
from agent_circus.images import ImageEntry
from agent_circus.layers import LayerCache, layer_cache_dir
from agent_circus.msb import MsbCommandError, MsbInvoker
from agent_circus.oci.blobs import BlobCache, default_blob_cache_dir
from agent_circus.oci.platform import host_platform
from agent_circus.oci.state import (
    BaseImageState,
    default_state_path,
    save_base_state,
)
from agent_circus.prune import (
    PruneInputs,
    PrunePlan,
    image_label,
    plan_prune,
    run_prune,
)
from agent_circus.skills_installer import installer_lock

runner = CliRunner()

#: Epoch seconds far in the past; the plan time is two hours later.
OLD = 1_000_000_000.0
NOW = datetime.fromtimestamp(OLD + 2 * 3600, UTC)

TAG_REMOVED = f"localhost/agent-circus:{'a' * 12}"
TAG_IN_USE = f"localhost/agent-circus:{'b' * 12}"
TAG_MISSING = f"localhost/agent-circus:{'c' * 12}"
TAG_LEGACY = "docker.io/library/msb-agents:26"
KEY_1 = "f" * 64
KEY_2 = "e" * 64
BLOB_HEX = "1" * 64
REF_X = "ghcr.io/example/base-x:1"
REF_Y = "ghcr.io/example/base-y:1"


def _environ(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }


def _entry(tag: str, layers: dict[str, str]) -> CompositeEntry:
    """Build one composite index entry."""
    return CompositeEntry(
        tag=tag,
        base_manifest_digest="sha256:" + "1" * 64,
        layers=layers,
        recorded_at="2026-12-12T00:00:00Z",
    )


def _write_layer(cache: LayerCache, key: str) -> None:
    """Write a full layer (tar and record) into the cache root."""
    cache.root.mkdir(parents=True, exist_ok=True)
    cache.tar_path(key).write_bytes(b"tar-bytes")
    cache.record_path(key).write_text("{}")
    os.utime(cache.tar_path(key), (OLD, OLD))
    os.utime(cache.record_path(key), (OLD, OLD))


def _write_blob(tmp_path: Path, hex_part: str) -> Path:
    """Write one blob file into the blob cache; returns its path."""
    folder = default_blob_cache_dir(_environ(tmp_path)) / "sha256"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / hex_part
    path.write_bytes(b"blob-bytes")
    os.utime(path, (OLD, OLD))
    return path


def _write_orphan_layer_file(cache: LayerCache) -> Path:
    """Write one orphan file into the layer cache root; returns its path."""
    cache.root.mkdir(parents=True, exist_ok=True)
    path = cache.root / "leftover.tmp"
    path.write_bytes(b"orphan-bytes")
    os.utime(path, (OLD, OLD))
    return path


def _store_base_of_other_reference(tmp_path: Path) -> str:
    """Store a base for reference Y: state file plus all blobs.

    :param tmp_path: Root of the isolated XDG folders.
    :returns: Hex part of the manifest digest.
    """
    config_hex = sha256_hex(b"config-bytes")
    layer_hex = sha256_hex(b"layer-bytes")
    manifest_bytes = json.dumps(
        {
            "config": {
                "mediaType": "application/vnd.docker.container.image.v1+json",
                "digest": f"sha256:{config_hex}",
                "size": 12,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                    "digest": f"sha256:{layer_hex}",
                    "size": 11,
                }
            ],
        }
    ).encode()
    manifest_hex = sha256_hex(manifest_bytes)
    folder = default_blob_cache_dir(_environ(tmp_path)) / "sha256"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / manifest_hex).write_bytes(manifest_bytes)
    (folder / config_hex).write_bytes(b"config-bytes")
    (folder / layer_hex).write_bytes(b"layer-bytes")
    save_base_state(
        default_state_path(_environ(tmp_path)),
        BaseImageState(
            reference=REF_Y,
            manifest_digest=f"sha256:{manifest_hex}",
            platform=host_platform(),
            image_api="1.0.0",
            pulled_at="2026-12-12T00:00:00Z",
        ),
    )
    return manifest_hex


def _make_plan(
    tmp_path: Path,
    *,
    images: list[ImageEntry],
    in_use: list[str] | None = None,
    index_entries: dict[str, dict[str, str]] | None = None,
    legacy: bool = False,
) -> tuple[PrunePlan, LayerCache, Path]:
    """Build a plan from real caches below tmp_path."""
    layer_cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    index_path = default_composite_index_path(_environ(tmp_path))
    for tag, layers in (index_entries or {}).items():
        record_composite(index_path, _entry(tag, layers))
    blob_cache = BlobCache(default_blob_cache_dir(_environ(tmp_path)))
    inputs = PruneInputs(
        images=images,
        images_in_use=frozenset(in_use or ()),
        current_tag=None,
        current_keys=None,
        stored_base=None,
        index=load_composite_index(index_path),
        layer_listing=layer_cache.entries(),
        blob_listing=blob_cache.entries(),
        now=NOW,
        legacy=legacy,
    )
    return plan_prune(inputs), layer_cache, index_path


def _completed(
    rc: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


def test_run_prune_removes_images_layers_and_blobs(tmp_path: Path) -> None:
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _write_layer(cache, KEY_1)
    _write_blob(tmp_path, BLOB_HEX)
    cache.incoming_dir.mkdir(parents=True)
    (cache.incoming_dir / "leftover.tar").write_bytes(b"x")
    plan, cache, index_path = _make_plan(
        tmp_path,
        images=[
            ImageEntry(reference=TAG_REMOVED, size_bytes=2048),
            ImageEntry(reference=TAG_IN_USE, size_bytes=1024),
        ],
    )
    lines: list[str] = []
    invoker = FakeInvoker([_completed(0), _completed(0)])

    result = run_prune(
        cast(MsbInvoker, invoker),
        plan,
        layer_cache=cache,
        index_path=index_path,
        progress=lines.append,
    )

    assert result.removed_images == (TAG_REMOVED, TAG_IN_USE)
    assert result.freed_images == 3072
    assert result.removed_layer_keys == (KEY_1,)
    assert result.removed_blob_digests == (f"sha256:{BLOB_HEX}",)
    assert not cache.tar_path(KEY_1).exists()
    assert not cache.record_path(KEY_1).exists()
    assert not (
        default_blob_cache_dir(_environ(tmp_path)) / "sha256" / BLOB_HEX
    ).exists()
    # The work folders exist and are empty again.
    assert cache.incoming_dir.is_dir()
    assert list(cache.incoming_dir.iterdir()) == []
    assert (
        result.freed_total
        == result.freed_images + result.freed_layers + result.freed_blobs
    )
    assert lines[0] == f"Removed image {TAG_REMOVED} (2.0 KiB)."
    assert lines[1] == f"Removed image {TAG_IN_USE} (1.0 KiB)."


def test_run_prune_keeps_layers_of_image_that_is_in_use(tmp_path: Path) -> None:
    plan, cache, index_path = _make_plan(
        tmp_path,
        images=[ImageEntry(reference=TAG_REMOVED, size_bytes=10)],
        index_entries={TAG_REMOVED: {"pi": KEY_1}},
    )
    _write_layer(cache, KEY_1)
    lines: list[str] = []
    invoker = FakeInvoker([_completed(1, stderr="image is in use by sandbox x")])

    result = run_prune(
        cast(MsbInvoker, invoker),
        plan,
        layer_cache=cache,
        index_path=index_path,
        progress=lines.append,
    )

    assert result.removed_images == ()
    assert result.kept_images == (TAG_REMOVED,)
    assert lines == [f"Kept image {TAG_REMOVED}: a sandbox or snapshot uses it."]
    # The index entry and its layers stay.
    assert set(load_composite_index(index_path)) == {TAG_REMOVED}
    assert cache.tar_path(KEY_1).exists()
    assert cache.record_path(KEY_1).exists()


def test_run_prune_continues_after_other_image_remove_failure(tmp_path: Path) -> None:
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _write_layer(cache, KEY_1)
    _write_blob(tmp_path, BLOB_HEX)
    plan, cache, index_path = _make_plan(
        tmp_path,
        images=[
            ImageEntry(reference=TAG_IN_USE, size_bytes=10),
            ImageEntry(reference=TAG_REMOVED, size_bytes=10),
        ],
        index_entries={TAG_REMOVED: {"pi": KEY_1}},
    )
    lines: list[str] = []
    invoker = FakeInvoker([_completed(1, stderr="msb exploded"), _completed(0)])

    result = run_prune(
        cast(MsbInvoker, invoker),
        plan,
        layer_cache=cache,
        index_path=index_path,
        progress=lines.append,
    )

    assert result.removed_images == (TAG_REMOVED,)
    assert TAG_IN_USE in result.kept_images
    assert any("Warning: could not remove image" in line for line in lines)
    # Prune went on: the other image, its layers, and the blob are gone.
    assert result.removed_layer_keys == (KEY_1,)
    assert result.removed_blob_digests == (f"sha256:{BLOB_HEX}",)
    assert not cache.tar_path(KEY_1).exists()
    # The removed image's entry is forgotten; the failed image has no
    # entry to keep.
    assert set(load_composite_index(index_path)) == set()


def test_run_prune_forgets_only_removed_tags(tmp_path: Path) -> None:
    plan, cache, index_path = _make_plan(
        tmp_path,
        images=[
            ImageEntry(reference=TAG_REMOVED, size_bytes=10),
            ImageEntry(reference=TAG_IN_USE, size_bytes=10),
        ],
        in_use=[TAG_IN_USE],
        index_entries={
            TAG_REMOVED: {"pi": KEY_1},
            TAG_IN_USE: {"pi": KEY_2},
            TAG_MISSING: {"pi": KEY_1},
        },
    )
    invoker = FakeInvoker([_completed(0)])

    result = run_prune(
        cast(MsbInvoker, invoker), plan, layer_cache=cache, index_path=index_path
    )

    assert result.forgotten_tags == tuple(sorted((TAG_REMOVED, TAG_MISSING)))
    assert set(load_composite_index(index_path)) == {TAG_IN_USE}


def test_run_prune_resets_work_folders(tmp_path: Path) -> None:
    plan, cache, index_path = _make_plan(
        tmp_path, images=[ImageEntry(reference=TAG_REMOVED, size_bytes=10)]
    )
    cache.incoming_dir.mkdir(parents=True)
    (cache.incoming_dir / "partial.tar").write_bytes(b"x")
    cache.staging_dir.mkdir(parents=True)
    (cache.staging_dir / "def").write_text("x")
    invoker = FakeInvoker([_completed(0)])

    run_prune(cast(MsbInvoker, invoker), plan, layer_cache=cache, index_path=index_path)

    assert cache.incoming_dir.is_dir() and list(cache.incoming_dir.iterdir()) == []
    assert cache.staging_dir.is_dir() and list(cache.staging_dir.iterdir()) == []


def test_image_label_with_and_without_size() -> None:
    assert image_label(TAG_REMOVED, 2048) == f"{TAG_REMOVED} (2.0 KiB)"
    assert image_label(TAG_REMOVED, None) == TAG_REMOVED


# --- CLI tests ---------------------------------------------------------------


class PruneInvoker:
    """Invoker double that answers image list, list, and image remove."""

    def __init__(self, behavior: dict[str, Any]) -> None:
        self.behavior = behavior
        self.calls: list[list[str]] = []

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:2] == ["image", "list"]:
            error = self.behavior.get("image_list_error")
            if isinstance(error, Exception):
                raise error
            return _completed(0, stdout=self.behavior.get("image_list", "[]"))
        if args[0] == "list":
            return _completed(0, stdout=self.behavior.get("list_output", "[]"))
        if args[:2] == ["image", "remove"]:
            failures = self.behavior.get("remove_failures", {})
            if args[2] in failures:
                return _completed(1, stderr=failures[args[2]])
            return _completed(0)
        return _completed(0, stdout="[]")


@pytest.fixture
def pruner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate the XDG paths and patch the CLI to use PruneInvoker."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake/msb"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.8.4")
    (tmp_path / "ws").mkdir()
    return tmp_path


def _patch_invoker(
    monkeypatch: pytest.MonkeyPatch, behavior: dict[str, Any]
) -> PruneInvoker:
    invoker = PruneInvoker(behavior)
    from conftest import CallsGateway

    monkeypatch.setattr(cli_module, "MsbInvoker", lambda binary: invoker)
    monkeypatch.setattr(
        cli_module,
        "create_gateway",
        lambda b: CallsGateway(invoker.run),
    )
    return invoker


def test_image_prune_dry_run_changes_nothing(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = LayerCache(layer_cache_dir(_environ(pruner)))
    _write_layer(cache, KEY_1)
    _write_blob(pruner, BLOB_HEX)
    image_list = f'[{{"reference": "{TAG_REMOVED}", "size_bytes": 2048}}]'
    invoker = _patch_invoker(monkeypatch, {"image_list": image_list})

    result = runner.invoke(
        app, ["image", "prune", "-w", str(pruner / "ws"), "--dry-run"]
    )

    assert result.exit_code == 0
    assert f"Would remove image {TAG_REMOVED} (2.0 KiB)." in result.output
    assert "Would remove 1 harness layer (" in result.output
    assert "Would remove 1 base blob (" in result.output
    assert "Would free about" in result.output
    # Nothing changed: only the two list calls ran.
    # The sandbox list and the image list both go through the gateway,
    # whose fake records them as plain list calls.
    assert invoker.calls == [
        ["list", "--format", "json"],
        ["image", "list", "--format", "json"],
    ]
    assert cache.tar_path(KEY_1).exists()
    assert (default_blob_cache_dir(_environ(pruner)) / "sha256" / BLOB_HEX).exists()


def test_image_prune_dry_run_takes_no_lock(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_invoker(monkeypatch, {})
    with installer_lock(harness_installer_lock_path(), description="test holder"):
        result = runner.invoke(
            app, ["image", "prune", "-w", str(pruner / "ws"), "--dry-run"]
        )
    assert result.exit_code == 0


def test_image_prune_prints_freed_space(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = LayerCache(layer_cache_dir(_environ(pruner)))
    _write_layer(cache, KEY_1)
    _write_blob(pruner, BLOB_HEX)
    image_list = (
        f'[{{"reference": "{TAG_REMOVED}", "size_bytes": 2048}},'
        f'{{"reference": "{TAG_IN_USE}"}}]'
    )
    list_output = f'[{{"name": "agents-p", "image": "{TAG_IN_USE}"}}]'
    invoker = _patch_invoker(
        monkeypatch, {"image_list": image_list, "list_output": list_output}
    )

    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])

    assert result.exit_code == 0
    assert f"Removed image {TAG_REMOVED} (2.0 KiB)." in result.output
    assert f"Kept image {TAG_IN_USE}: a sandbox or snapshot uses it." in result.output
    assert "Removed 1 harness layer (" in result.output
    assert "Removed 1 base blob (" in result.output
    assert "Freed about" in result.output
    assert ["image", "remove", TAG_REMOVED] in invoker.calls
    assert ["image", "remove", TAG_IN_USE] not in invoker.calls
    assert not cache.tar_path(KEY_1).exists()


def test_image_prune_reports_leftover_files_without_layers(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = LayerCache(layer_cache_dir(_environ(pruner)))
    _write_orphan_layer_file(cache)
    _patch_invoker(monkeypatch, {"image_list": "[]", "list_output": "[]"})

    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])

    assert result.exit_code == 0
    assert "Removed leftover files from the layer cache (12 B)." in result.output
    assert "harness layers" not in result.output
    assert "Nothing to remove." not in result.output


def test_image_prune_dry_run_reports_leftover_files_without_layers(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = LayerCache(layer_cache_dir(_environ(pruner)))
    _write_orphan_layer_file(cache)
    _patch_invoker(monkeypatch, {"image_list": "[]", "list_output": "[]"})

    result = runner.invoke(
        app, ["image", "prune", "-w", str(pruner / "ws"), "--dry-run"]
    )

    assert result.exit_code == 0
    assert "Would remove leftover files from the layer cache (12 B)." in result.output
    assert "harness layers" not in result.output
    assert "Nothing to remove." not in result.output


def test_image_prune_prints_nothing_to_remove(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_invoker(monkeypatch, {"image_list": "[]", "list_output": "[]"})
    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])
    assert result.exit_code == 0
    assert "Nothing to remove." in result.output


def test_image_prune_warns_and_continues_without_valid_config(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (pruner / "ws" / ".agent-circus").mkdir()
    (pruner / "ws" / ".agent-circus" / "config.toml").write_text("[[broken")
    _patch_invoker(monkeypatch, {"image_list": "[]", "list_output": "[]"})
    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])
    assert result.exit_code == 0
    assert "Warning: cannot read the project configuration" in result.output
    assert "Nothing to remove." in result.output


def test_image_prune_keeps_stored_base_of_other_reference(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One state file holds the stored base for all projects. The config
    # here names reference X, the state names reference Y with all its
    # blobs in the blob cache: Y's blobs and Y's base tag stay.
    config_dir = pruner / "ws" / ".agent-circus"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(f'[image]\nbase = "{REF_X}"\n')
    manifest_hex = _store_base_of_other_reference(pruner)
    base_tag = f"localhost/agent-circus-base:{manifest_hex[:12]}"
    image_list = (
        f'[{{"reference": "{TAG_REMOVED}", "size_bytes": 2048}},'
        f'{{"reference": "{base_tag}", "size_bytes": 4096}}]'
    )
    invoker = _patch_invoker(monkeypatch, {"image_list": image_list})

    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])

    assert result.exit_code == 0
    assert ["image", "remove", TAG_REMOVED] in invoker.calls
    assert ["image", "remove", base_tag] not in invoker.calls
    assert f"Removed image {TAG_REMOVED}" in result.output
    # Y's blobs stay in the blob cache.
    folder = default_blob_cache_dir(_environ(pruner)) / "sha256"
    assert (folder / manifest_hex).exists()


def test_image_prune_plans_inside_installer_lock(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoker = _patch_invoker(monkeypatch, {})
    real_lock = cli_module.installer_lock

    def locking_lock(path: Path, description: str = "test") -> Any:
        invoker.calls.append(["<lock>"])
        return real_lock(path, description=description)

    monkeypatch.setattr(cli_module, "installer_lock", locking_lock)

    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])

    assert result.exit_code == 0
    # The plan is computed while the lock is held: the lock comes first,
    # then the msb listings.
    assert invoker.calls[0] == ["<lock>"]
    assert ["image", "list", "--format", "json"] in invoker.calls


def test_image_prune_reports_removal_without_size(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_list = f'[{{"reference": "{TAG_REMOVED}"}}]'
    _patch_invoker(monkeypatch, {"image_list": image_list})

    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])

    assert result.exit_code == 0
    assert f"Removed image {TAG_REMOVED}." in result.output
    assert "Nothing to remove." not in result.output


def test_image_prune_dry_run_reports_removal_without_size(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_list = f'[{{"reference": "{TAG_REMOVED}"}}]'
    _patch_invoker(monkeypatch, {"image_list": image_list})

    result = runner.invoke(
        app, ["image", "prune", "-w", str(pruner / "ws"), "--dry-run"]
    )

    assert result.exit_code == 0
    assert f"Would remove image {TAG_REMOVED}." in result.output
    assert "Nothing to remove." not in result.output


def test_image_prune_stops_when_msb_list_fails(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_invoker(
        monkeypatch,
        {"image_list_error": MsbCommandError("msb list failed", returncode=1)},
    )
    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])
    assert result.exit_code == 1
    assert "Error:" in result.output


def test_image_prune_stops_when_installer_lock_is_busy(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_invoker(monkeypatch, {})
    with installer_lock(harness_installer_lock_path(), description="test holder"):
        result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])
    assert result.exit_code == 1
    assert "Error:" in result.output


def test_image_prune_legacy_removes_unused_2x_images(
    pruner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_list = f'[{{"reference": "{TAG_LEGACY}", "size_bytes": 5}}]'
    invoker = _patch_invoker(monkeypatch, {"image_list": image_list})

    result = runner.invoke(app, ["image", "prune", "-w", str(pruner / "ws")])
    assert result.exit_code == 0
    assert ["image", "remove", TAG_LEGACY] not in invoker.calls

    result = runner.invoke(
        app, ["image", "prune", "-w", str(pruner / "ws"), "--legacy"]
    )
    assert result.exit_code == 0
    assert ["image", "remove", TAG_LEGACY] in invoker.calls
    assert f"Removed image {TAG_LEGACY}" in result.output
