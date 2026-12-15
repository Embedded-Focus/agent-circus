"""Tests for the layer key and the layer cache."""

from __future__ import annotations

import io
import json
import logging
import tarfile
from pathlib import Path
from typing import Any

import pytest
from harness_helpers import builtin_selection

from agent_circus.exceptions import HarnessError, HarnessInstallError
from agent_circus.layers import (
    LAYER_FORMAT,
    LayerCache,
    compute_layer_key,
    layer_cache_dir,
)
from agent_circus.oci.compose import layer_diff_id


def _write_definition(root: Path) -> Path:
    """Write a small definition folder with three files."""
    folder = root / "pi"
    (folder / "sub").mkdir(parents=True)
    (folder / "harness.toml").write_text('name = "pi"\n')
    (folder / "install.sh").write_text("#!/bin/sh\n")
    (folder / "sub" / "notes.txt").write_text("hello\n")
    return folder


def _environ(tmp_path: Path) -> dict[str, str]:
    return {"HOME": str(tmp_path / "home"), "XDG_CACHE_HOME": str(tmp_path / "cache")}


def test_layer_cache_dir_uses_xdg_cache_home(tmp_path: Path) -> None:
    assert layer_cache_dir(_environ(tmp_path)) == (
        tmp_path / "cache" / "agent-circus" / "layers"
    )


def test_layer_cache_dir_falls_back_to_home(tmp_path: Path) -> None:
    environ = {"HOME": str(tmp_path / "home"), "XDG_CACHE_HOME": ""}
    assert layer_cache_dir(environ) == (
        tmp_path / "home" / ".cache" / "agent-circus" / "layers"
    )


def test_layer_cache_dir_ignores_relative_xdg_cache_home(tmp_path: Path) -> None:
    environ = {"HOME": str(tmp_path / "home"), "XDG_CACHE_HOME": "relative/cache"}
    assert layer_cache_dir(environ) == (
        tmp_path / "home" / ".cache" / "agent-circus" / "layers"
    )


def test_layer_key_is_stable_for_same_input(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    copy = _write_definition(tmp_path / "two")
    assert compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64") == (
        compute_layer_key(copy, "pi", {"pi": "1.9.0"}, 1, "amd64")
    )


def test_layer_key_changes_when_file_content_changes(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    first = compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")
    (folder / "install.sh").write_text("#!/bin/sh\n# changed\n")
    assert compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64") != first


def test_layer_key_changes_when_file_is_added(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    first = compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")
    (folder / "extra.txt").write_text("new\n")
    assert compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64") != first


def test_layer_key_changes_when_executable_bit_changes(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    first = compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")
    (folder / "harness.toml").chmod(0o755)
    assert compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64") != first


def test_layer_key_changes_with_versions(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    first = compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")
    assert compute_layer_key(folder, "pi", {"pi": "1.9.1"}, 1, "amd64") != first


def test_layer_key_changes_with_image_api_major(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    first = compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")
    assert compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 2, "amd64") != first


def test_layer_key_changes_with_arch(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    first = compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")
    assert compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "arm64") != first


def test_layer_key_does_not_depend_on_version_order(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    assert compute_layer_key(folder, "pi", {"pi": "1", "pi-acp": "2"}, 1, "amd64") == (
        compute_layer_key(folder, "pi", {"pi-acp": "2", "pi": "1"}, 1, "amd64")
    )


def test_layer_key_keeps_latest_as_literal(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    assert compute_layer_key(folder, "pi", {"pi": "latest"}, 1, "amd64") != (
        compute_layer_key(folder, "pi", {"pi": "1.9.1"}, 1, "amd64")
    )


def test_layer_key_rejects_symlink_in_folder(tmp_path: Path) -> None:
    folder = _write_definition(tmp_path / "one")
    (folder / "link").symlink_to(folder / "harness.toml")
    with pytest.raises(HarnessError, match="symbolic link"):
        compute_layer_key(folder, "pi", {"pi": "1.9.0"}, 1, "amd64")


def _small_tar(path: Path) -> None:
    with tarfile.open(path, "w") as tar:
        data = b"layer-content"
        info = tarfile.TarInfo("opt/harnesses/pi/bin/pi")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))


@pytest.fixture
def cache(tmp_path: Path) -> LayerCache:
    return LayerCache(tmp_path / "layers")


def _stage_incoming(cache: LayerCache, key: str, versions: dict[str, str]) -> None:
    """Write the files of a finished install into .incoming."""
    incoming = cache.incoming_dir
    incoming.mkdir(parents=True, exist_ok=True)
    _small_tar(incoming / f"{key}.tar")
    (incoming / f"{key}.versions.json").write_text(json.dumps(versions))
    (incoming / f"{key}.log").write_text("install log\n")


def test_accept_moves_files_and_writes_record(
    tmp_path: Path, cache: LayerCache
) -> None:
    key = "a" * 64
    _stage_incoming(cache, key, {"pi": "1.9.1"})
    record = cache.accept(
        key,
        "pi",
        {"pi": "1.9.1"},
        1,
        "amd64",
        seconds=4.2,
    )
    assert record.key == key
    assert record.harness == "pi"
    assert record.wanted_versions == {"pi": "1.9.1"}
    assert record.installed_versions == {"pi": "1.9.1"}
    assert record.diff_id == layer_diff_id(cache.tar_path(key))
    assert record.size == cache.tar_path(key).stat().st_size
    assert record.image_api_major == 1
    assert record.arch == "amd64"
    assert record.created.endswith("Z")
    assert record.seconds == pytest.approx(4.2)
    assert cache.tar_path(key).is_file()
    assert cache.log_path(key).is_file()
    assert cache.record_path(key).is_file()
    assert not list(cache.incoming_dir.iterdir())
    document: dict[str, Any] = json.loads(cache.record_path(key).read_text())
    assert document["format"] == LAYER_FORMAT
    assert document["harness"] == "pi"


def test_accept_without_log_still_writes_record(
    tmp_path: Path, cache: LayerCache
) -> None:
    key = "b" * 64
    incoming = cache.incoming_dir
    incoming.mkdir(parents=True)
    _small_tar(incoming / f"{key}.tar")
    (incoming / f"{key}.versions.json").write_text(json.dumps({"pi": "1.9.1"}))
    record = cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)
    assert record.key == key
    assert not cache.log_path(key).exists()
    assert cache.get(key) == record


def test_accept_rejects_missing_versions_file(
    tmp_path: Path, cache: LayerCache
) -> None:
    key = "c" * 64
    cache.incoming_dir.mkdir(parents=True)
    _small_tar(cache.incoming_dir / f"{key}.tar")
    with pytest.raises(HarnessInstallError, match=r".c{64}\.versions\.json is missing"):
        cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)


def test_accept_rejects_missing_tar(tmp_path: Path, cache: LayerCache) -> None:
    key = "d" * 64
    cache.incoming_dir.mkdir(parents=True)
    (cache.incoming_dir / f"{key}.versions.json").write_text("{}")
    with pytest.raises(HarnessInstallError, match=f"{key}.tar is missing"):
        cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)


def test_accept_rejects_extra_version_key(tmp_path: Path, cache: LayerCache) -> None:
    key = "e" * 64
    _stage_incoming(cache, key, {"pi": "1.9.1", "extra": "1.0.0"})
    with pytest.raises(HarnessInstallError, match="extra"):
        cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)


def test_accept_rejects_missing_version_key(tmp_path: Path, cache: LayerCache) -> None:
    key = "f" * 64
    _stage_incoming(cache, key, {"pi-acp": "0.0.36"})
    with pytest.raises(HarnessInstallError, match=r"missing keys: pi"):
        cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)


def test_accept_rejects_empty_version_value(tmp_path: Path, cache: LayerCache) -> None:
    key = "0" * 64
    _stage_incoming(cache, key, {"pi": ""})
    with pytest.raises(HarnessInstallError, match="non-empty string"):
        cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)


def test_get_returns_record(cache: LayerCache) -> None:
    key = "1" * 64
    _stage_incoming(cache, key, {"pi": "1.9.1"})
    record = cache.accept(key, "pi", {"pi": "1.9.1"}, 1, "amd64", seconds=1.0)
    assert cache.get(key) == record


def test_get_returns_none_without_record_file(
    cache: LayerCache, caplog: pytest.LogCaptureFixture
) -> None:
    key = "2" * 64
    with caplog.at_level(logging.DEBUG):
        assert cache.get(key) is None


def test_get_returns_none_for_broken_record(
    tmp_path: Path, cache: LayerCache, caplog: pytest.LogCaptureFixture
) -> None:
    key = "3" * 64
    cache.root.mkdir(parents=True, exist_ok=True)
    _small_tar(cache.tar_path(key))
    cache.record_path(key).write_text("{not json")
    with caplog.at_level(logging.DEBUG):
        assert cache.get(key) is None


def test_get_returns_none_for_record_with_wrong_key(
    tmp_path: Path, cache: LayerCache
) -> None:
    key = "4" * 64
    cache.root.mkdir(parents=True, exist_ok=True)
    _small_tar(cache.tar_path(key))
    cache.record_path(key).write_text(
        json.dumps({"key": "5" * 64, "harness": "pi", "format": LAYER_FORMAT})
    )
    assert cache.get(key) is None


def test_cache_rejects_bad_key(cache: LayerCache) -> None:
    with pytest.raises(ValueError, match="layer key"):
        cache.tar_path("nothex")


def test_reset_work_dirs_empties_incoming_and_staging(
    tmp_path: Path, cache: LayerCache
) -> None:
    key = "6" * 64
    _stage_incoming(cache, key, {"pi": "1.9.1"})
    staging = cache.staging_dir
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "pi").mkdir()
    (staging / "pi" / "harness.toml").write_text('name = "pi"\n')
    cache.reset_work_dirs()
    assert cache.incoming_dir.is_dir()
    assert cache.staging_dir.is_dir()
    assert list(cache.incoming_dir.iterdir()) == []
    assert list(cache.staging_dir.iterdir()) == []


# --- Harness status (7a) --------------------------------------------------------


def _statuses_environ(tmp_path: Path) -> dict[str, str]:
    return {"HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "config")}


def test_harness_statuses_lists_all_with_layer_state(tmp_path: Path) -> None:
    from agent_circus.config import parse_config
    from agent_circus.layers import harness_statuses

    config = parse_config({})
    cache = LayerCache(tmp_path / "layers")
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, None, _statuses_environ(tmp_path)
    )
    names = [status.name for status in statuses]
    assert names == sorted(names)
    assert {"claude-code", "codex", "opencode", "pi"} <= set(names)
    pi = next(status for status in statuses if status.name == "pi")
    assert pi.source is not None
    assert pi.enabled is True
    builtin_pi = builtin_selection(tmp_path).get("pi")
    assert builtin_pi is not None
    assert pi.versions == builtin_pi.versions
    assert pi.key is None
    assert pi.record is None
    assert pi.error is None


def test_harness_statuses_computes_key_and_record(tmp_path: Path) -> None:
    from agent_circus.config import parse_config
    from agent_circus.layers import harness_statuses

    config = parse_config({})
    cache = LayerCache(tmp_path / "layers")
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, (1, "amd64"), _statuses_environ(tmp_path)
    )
    pi = next(status for status in statuses if status.name == "pi")
    assert pi.key is not None
    assert pi.record is None
    # Cache the layer; the status then shows the record.
    cache.reset_work_dirs()
    key = pi.key
    cache.incoming_dir.mkdir(parents=True, exist_ok=True)
    _small_tar(cache.incoming_dir / f"{key}.tar")
    (cache.incoming_dir / f"{key}.versions.json").write_text(
        json.dumps({"pi": "1.9.0", "pi-acp": "0.0.36"})
    )
    record = cache.accept(
        key, "pi", {"pi": "1.9.0", "pi-acp": "0.0.36"}, 1, "amd64", seconds=1.0
    )
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, (1, "amd64"), _statuses_environ(tmp_path)
    )
    pi = next(status for status in statuses if status.name == "pi")
    assert pi.record == record


def test_harness_statuses_reports_broken_definition(tmp_path: Path) -> None:
    from agent_circus.config import parse_config
    from agent_circus.layers import harness_statuses

    config = parse_config({})
    broken = tmp_path / "config" / "agent-circus" / "harnesses" / "broken"
    broken.mkdir(parents=True)
    (broken / "harness.toml").write_bytes(b"name = ")
    cache = LayerCache(tmp_path / "layers")
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, None, _statuses_environ(tmp_path)
    )
    broken_status = next(status for status in statuses if status.name == "broken")
    assert broken_status.source is None
    assert broken_status.enabled is False
    assert broken_status.versions == {}
    assert broken_status.error is not None
    assert "harness.toml" in broken_status.error


def test_harness_statuses_names_enabled_harness_without_definition(
    tmp_path: Path,
) -> None:
    from agent_circus.config import parse_config
    from agent_circus.layers import harness_statuses

    config = parse_config({"harnesses": {"enabled": ["nope"]}})
    cache = LayerCache(tmp_path / "layers")
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, None, _statuses_environ(tmp_path)
    )
    nope = next(status for status in statuses if status.name == "nope")
    assert nope.enabled is True
    assert nope.error is not None


def test_harness_statuses_reports_unknown_pin_key(tmp_path: Path) -> None:
    from agent_circus.config import parse_config
    from agent_circus.layers import harness_statuses

    config = parse_config({"harnesses": {"pi": {"versions": {"nope-key": "1.0"}}}})
    cache = LayerCache(tmp_path / "layers")
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, (1, "amd64"), _statuses_environ(tmp_path)
    )
    pi = next(status for status in statuses if status.name == "pi")
    assert pi.error is not None
    assert "nope-key" in pi.error


def test_harness_statuses_applies_pin_to_versions(tmp_path: Path) -> None:
    from agent_circus.config import parse_config
    from agent_circus.layers import harness_statuses

    config = parse_config({"harnesses": {"pi": {"versions": {"pi": "1.9.1"}}}})
    cache = LayerCache(tmp_path / "layers")
    statuses = harness_statuses(
        config, tmp_path / "ws", cache, (1, "amd64"), _statuses_environ(tmp_path)
    )
    pi = next(status for status in statuses if status.name == "pi")
    assert pi.versions == {"pi": "1.9.1", "pi-acp": "0.0.36"}
    assert pi.error is None


def test_layer_cache_entries_lists_full_layers_and_orphans(tmp_path: Path) -> None:
    import os

    from agent_circus.layers import LayerListing

    cache = LayerCache(tmp_path / "cache")
    root = cache.root
    root.mkdir(parents=True)
    full_with_log = "a" * 64
    full_without_log = "b" * 64
    for name, with_log in ((full_with_log, True), (full_without_log, False)):
        (root / f"{name}.tar").write_bytes(b"tar")
        (root / f"{name}.json").write_text("{}")
        if with_log:
            (root / f"{name}.log").write_text("log")
    # Orphans: a tar without its record, a record without its tar, a log
    # alone, a file with an invalid key name, and a temporary record.
    orphan_tar = "c" * 64
    orphan_record = "d" * 64
    (root / f"{orphan_tar}.tar").write_bytes(b"x" * 7)
    (root / f"{orphan_record}.json").write_text("{}")
    (root / ("e" * 64 + ".log")).write_text("log")
    (root / "notes.txt").write_text("junk")
    (root / ".tmp-record").write_text("{}")
    # The work folders are never listed, also not their contents.
    cache.incoming_dir.mkdir()
    (cache.incoming_dir / ("f" * 64 + ".tar")).write_bytes(b"incoming")

    old = 1_000_000.0
    new = 2_000_000.0
    os.utime(root / f"{full_with_log}.tar", (new, new))
    os.utime(root / f"{full_with_log}.json", (old, old))
    os.utime(root / f"{full_with_log}.log", (old, old))

    listing = cache.entries()

    assert isinstance(listing, LayerListing)
    assert [layer.key for layer in listing.layers] == [
        full_with_log,
        full_without_log,
    ]
    first = listing.layers[0]
    assert first.tar_path == root / f"{full_with_log}.tar"
    assert first.record_path == root / f"{full_with_log}.json"
    assert first.log_path == root / f"{full_with_log}.log"
    # The size sums the files, the mtime is the newest one.
    assert first.size == 3 + 2 + 3
    assert first.mtime == new
    assert listing.layers[1].log_path is None
    assert listing.layers[1].mtime == max(
        listing.layers[1].tar_path.stat().st_mtime,
        listing.layers[1].record_path.stat().st_mtime,
    )
    assert {orphan.path.name for orphan in listing.orphans} == {
        f"{orphan_tar}.tar",
        f"{orphan_record}.json",
        "e" * 64 + ".log",
        "notes.txt",
        ".tmp-record",
    }
    orphan = next(o for o in listing.orphans if o.path == root / f"{orphan_tar}.tar")
    assert orphan.size == 7
    assert orphan.mtime == (root / f"{orphan_tar}.tar").stat().st_mtime
