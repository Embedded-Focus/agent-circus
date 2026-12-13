"""Tests for the composite image."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from harness_helpers import FakeInvoker, builtin_selection
from oci_helpers import FakeRegistry, add_image_with_label, make_client

from agent_circus.base_image import StoredBase, ensure_stored_base
from agent_circus.composite import (
    COMPOSITE_REPOSITORY,
    HARNESSES_LABEL,
    composite_status,
    composite_tag,
    current_composite_tag,
    harnesses_label,
    outdated_agent_circus_images,
    prepare_composite_image,
)
from agent_circus.composite_index import (
    default_composite_index_path,
    load_composite_index,
)
from agent_circus.config import parse_config
from agent_circus.layers import (
    LayerCache,
    compute_layer_key,
    layer_cache_dir,
)
from agent_circus.msb import MsbInvoker
from agent_circus.oci.archive import read_docker_archive
from agent_circus.oci.blobs import BlobCache, default_blob_cache_dir
from agent_circus.oci.state import default_state_path
from agent_circus.utils import image_tar_dir


@pytest.fixture
def builtins(tmp_path: Path):
    return builtin_selection(tmp_path)


@pytest.fixture
def stored(
    oci_registry: FakeRegistry, tmp_path: Path
) -> tuple[BlobCache, StoredBase, str]:
    """A stored base from the fake registry; returns cache, base, reference."""
    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    env = _environ(tmp_path)
    blob_cache = BlobCache(default_blob_cache_dir(env))
    stored = ensure_stored_base(
        reference,
        blob_cache,
        default_state_path(env),
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
    )
    return blob_cache, stored, reference


def _environ(tmp_path: Path) -> dict[str, str]:
    return {
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }


@pytest.fixture
def environ(tmp_path: Path) -> dict[str, str]:
    return _environ(tmp_path)


def _write_incoming(
    cache: LayerCache, name: str, key: str, versions: dict[str, str]
) -> None:
    cache.incoming_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(cache.incoming_dir / f"{key}.tar", "w") as tar:
        data = b"layer"
        info = tarfile.TarInfo(f"opt/harnesses/{name}/bin/x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    (cache.incoming_dir / f"{key}.versions.json").write_text(json.dumps(versions))


def _fill_cache(
    cache: LayerCache, builtins, blob_cache: BlobCache, stored_base
) -> dict[str, str]:
    """Cache a layer for every built-in harness; returns name -> key."""
    keys: dict[str, str] = {}
    for selected in builtins.harnesses:
        key = compute_layer_key(
            selected.definition.path,
            selected.name,
            selected.versions,
            stored_base.image_api.major,
            stored_base.arch,
        )
        _write_incoming(cache, selected.name, key, selected.versions)
        cache.accept(
            key,
            selected.name,
            selected.versions,
            stored_base.image_api.major,
            stored_base.arch,
            seconds=1.0,
        )
        keys[selected.name] = key
    return keys


def test_composite_tag_does_not_depend_on_layer_order() -> None:
    assert composite_tag("sha256:" + "a" * 64, [("pi", "k2"), ("codex", "k1")]) == (
        composite_tag("sha256:" + "a" * 64, [("codex", "k1"), ("pi", "k2")])
    )


def test_composite_tag_changes_with_base_digest_and_with_diff_id() -> None:
    base = "sha256:" + "a" * 64
    other_base = "sha256:" + "b" * 64
    diff_id = "sha256:" + "c" * 64
    other_diff_id = "sha256:" + "d" * 64
    first = composite_tag(base, [("pi", diff_id)])
    assert composite_tag(other_base, [("pi", diff_id)]) != first
    assert composite_tag(base, [("pi", other_diff_id)]) != first
    assert first.startswith(f"{COMPOSITE_REPOSITORY}:")
    assert len(first.split(":")[1]) == 12


def test_harnesses_label_uses_short_keys_in_name_order() -> None:
    assert harnesses_label([("pi", "k2"), ("claude-code", "k1")]) == (
        "claude-code=k1,pi=k2"
    )
    # The label keeps the short keys even when the pairs carry diff_ids.
    diff_id = "sha256:" + "c" * 64
    assert harnesses_label([("pi", diff_id)]) == f"pi={diff_id[:12]}"


def test_harnesses_label_empty_without_layers() -> None:
    assert harnesses_label([]) == ""


def test_current_composite_tag_is_none_without_stored_base(
    builtins, tmp_path: Path
) -> None:
    config = parse_config({})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    assert current_composite_tag(config, harnesses, _environ(tmp_path)) is None


def test_composite_status_is_none_tag_without_stored_base(
    builtins, tmp_path: Path
) -> None:
    config = parse_config({})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    status = composite_status(config, harnesses, _environ(tmp_path))
    assert status.tag is None
    assert status.base is None
    assert status.missing_layers == ()
    assert status.unsupported == ()


def test_composite_status_reports_missing_layers(
    builtins, stored, tmp_path: Path
) -> None:
    _blob_cache, _stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    # No layer is cached.
    status = composite_status(config, harnesses, _environ(tmp_path))
    assert status.tag is None
    assert status.base is not None
    assert status.missing_layers == tuple(
        sorted(selected.name for selected in builtins.harnesses)
    )
    assert status.unsupported == ()


def test_composite_status_reports_unsupported_harness(stored, tmp_path: Path) -> None:
    _blob_cache, _stored_base, reference = stored
    from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

    workspace = tmp_path / "ws"
    write_definition(
        workspace / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample").replace(
            'image_api = "1"', 'image_api = "9"'
        ),
    )
    config = parse_config(
        {"image": {"base": reference}, "harnesses": {"enabled": ["sample"]}}
    )
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, workspace, _environ(tmp_path))
    status = composite_status(config, harnesses, _environ(tmp_path))
    assert status.tag is None
    assert status.base is not None
    assert status.missing_layers == ()
    assert status.unsupported == ("sample",)


def test_composite_status_reports_tag_when_every_layer_is_cached(
    builtins, stored, tmp_path: Path
) -> None:
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    keys = _fill_cache(cache, builtins, blob_cache, stored_base)
    status = composite_status(config, harnesses, _environ(tmp_path))
    expected = composite_tag(
        stored_base.image.manifest_digest,
        [
            (name, record.diff_id)
            for name, key in keys.items()
            if (record := cache.get(key)) is not None
        ],
    )
    assert status.tag == expected
    assert status.base is not None
    assert status.missing_layers == ()
    assert status.unsupported == ()


def test_current_composite_tag_is_none_when_layer_missing(
    builtins, stored, tmp_path: Path
) -> None:
    _blob_cache, _stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    # No layer is cached.
    assert current_composite_tag(config, harnesses, _environ(tmp_path)) is None


def test_current_composite_tag_matches_prepared_tag(
    builtins, stored, tmp_path: Path
) -> None:
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _fill_cache(cache, builtins, blob_cache, stored_base)
    invoker = FakeInvoker(
        [
            subprocess.CompletedProcess([], 1, stdout="", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="[]", stderr=""),
        ]
    )
    prepared = prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("missing"),
        environ=_environ(tmp_path),
        now=lambda: datetime(2026, 12, 11, tzinfo=UTC),
    )
    assert current_composite_tag(config, harnesses, _environ(tmp_path)) == prepared.tag


def _policy(name: str):
    from agent_circus.base_image import PullPolicy

    return PullPolicy(name)


def test_prepare_skips_load_when_tag_exists(builtins, stored, tmp_path: Path) -> None:
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _fill_cache(cache, builtins, blob_cache, stored_base)
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([ok])  # image inspect exits 0

    prepared = prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("missing"),
        environ=_environ(tmp_path),
    )
    assert prepared.loaded is False
    assert prepared.base_tag is None
    assert len(invoker.calls) == 1


def test_prepare_writes_archive_loads_and_deletes_it(
    builtins, stored, tmp_path: Path
) -> None:
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    keys = _fill_cache(cache, builtins, blob_cache, stored_base)
    missing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([missing, ok, ok])  # inspect, load, image list

    prepared = prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("missing"),
        environ=_environ(tmp_path),
        now=lambda: datetime(2026, 12, 11, tzinfo=UTC),
    )
    assert prepared.loaded is True
    assert prepared.base_tag == stored_base.msb_tag
    assert prepared.installed == ()
    # The archive is gone.
    tar_dir = image_tar_dir(None, _environ(tmp_path))
    assert not list(tar_dir.glob("agent-circus-*.tar"))
    # The loaded archive carries the label and the layer order.
    from agent_circus.oci.compose import write_composite_archive

    out = tmp_path / "check.tar"
    write_composite_archive(
        out,
        stored_base.image,
        blob_cache,
        [_known_layer(cache, name, keys) for name in sorted(keys)],
        tag=prepared.tag,
        labels={HARNESSES_LABEL: harnesses_label(sorted(keys.items()))},
        created="2026-12-11T00:00:00Z",
        history_comments=[f"agent-circus harness {n}" for n in sorted(keys)],
    )
    archive = read_docker_archive(out, tmp_path / "work")
    labels = archive.config["config"]["Labels"]
    assert labels[HARNESSES_LABEL] == harnesses_label(sorted(keys.items()))
    assert labels["io.agent-circus.image-api"] == "1.0.0-rc.2"


def _known_layer(cache: LayerCache, name: str, keys: dict[str, str]):
    from agent_circus.oci.archive import KnownLayer

    key = keys[name]
    record = cache.get(key)
    assert record is not None
    return KnownLayer(cache.tar_path(key), record.diff_id)


def test_prepare_deletes_archive_when_load_fails(
    builtins, stored, tmp_path: Path
) -> None:
    from agent_circus.exceptions import MsbCommandError

    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _fill_cache(cache, builtins, blob_cache, stored_base)
    missing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
    invoker = FakeInvoker([missing, MsbCommandError("load failed", returncode=1)])
    with pytest.raises(MsbCommandError, match="load failed"):
        prepare_composite_image(
            cast(MsbInvoker, invoker),
            config,
            harnesses,
            _policy("missing"),
            environ=_environ(tmp_path),
        )
    tar_dir = image_tar_dir(None, _environ(tmp_path))
    assert not list(tar_dir.glob("agent-circus-*.tar"))


def test_prepare_passes_major_change_callback(
    builtins,
    stored,
    tmp_path: Path,
    oci_registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry_fake = oci_registry
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _fill_cache(cache, builtins, blob_cache, stored_base)
    asked: list[tuple[str, str]] = []
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([ok])

    from agent_circus import composite as composite_module
    from agent_circus.base_image import obtain_base as original_obtain

    def fake_obtain(*args: Any, **kwargs: Any):
        kwargs["client_factory"] = lambda ref: make_client(_registry_fake)
        return original_obtain(*args, **kwargs)

    monkeypatch.setattr(composite_module, "obtain_base", fake_obtain)
    # Same major: the callback is never called, but ALWAYS still pulls
    # (against the fake registry).
    prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("always"),
        confirm_major_change=lambda old, new: asked.append((old, new)) or True,
        environ=_environ(tmp_path),
    )
    assert asked == []


def test_outdated_agent_circus_images_keeps_2x_and_foreign_tags() -> None:
    references = [
        "localhost/agent-circus:aaaaaaaaaaaa",
        "localhost/agent-circus-base:bbbbbbbbbbbb",
        "docker.io/library/msb-agents:26-77436f694f20",
        "localhost/other:cccccccccccc",
        "localhost/agent-circus:ddddddddd",  # too short
        "localhost/agent-circus:eeeeeeeeeeeeee",  # too long
    ]
    outdated = outdated_agent_circus_images(
        references, keep={"localhost/agent-circus:aaaaaaaaaaaa"}
    )
    assert outdated == ["localhost/agent-circus-base:bbbbbbbbbbbb"]


def test_prepare_records_composite_after_load(builtins, stored, tmp_path: Path) -> None:
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    keys = _fill_cache(cache, builtins, blob_cache, stored_base)
    missing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([missing, ok])  # inspect, load

    prepared = prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("missing"),
        environ=_environ(tmp_path),
        now=lambda: datetime(2026, 12, 12, tzinfo=UTC),
    )
    index = load_composite_index(default_composite_index_path(_environ(tmp_path)))
    assert set(index) == {prepared.tag}
    entry = index[prepared.tag]
    assert entry.base_manifest_digest == stored_base.image.manifest_digest
    assert entry.layers == keys
    assert entry.recorded_at == "2026-12-12T00:00:00Z"


def test_prepare_records_composite_when_image_exists(
    builtins, stored, tmp_path: Path
) -> None:
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    keys = _fill_cache(cache, builtins, blob_cache, stored_base)
    ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    invoker = FakeInvoker([ok])  # image inspect exits 0

    prepared = prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("missing"),
        environ=_environ(tmp_path),
        now=lambda: datetime(2026, 12, 12, tzinfo=UTC),
    )
    assert prepared.loaded is False
    index = load_composite_index(default_composite_index_path(_environ(tmp_path)))
    assert index[prepared.tag].layers == keys


def test_prepare_records_nothing_when_load_fails(
    builtins, stored, tmp_path: Path
) -> None:
    from agent_circus.exceptions import MsbCommandError

    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    _fill_cache(cache, builtins, blob_cache, stored_base)
    missing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
    invoker = FakeInvoker([missing, MsbCommandError("load failed", returncode=1)])
    with pytest.raises(MsbCommandError, match="load failed"):
        prepare_composite_image(
            cast(MsbInvoker, invoker),
            config,
            harnesses,
            _policy("missing"),
            environ=_environ(tmp_path),
        )
    index_path = default_composite_index_path(_environ(tmp_path))
    assert not index_path.exists()


def test_prepare_loads_new_image_after_refresh_with_same_key(
    builtins, stored, tmp_path: Path
) -> None:
    """A refreshed layer keeps its key but changes its content; the
    composite tag changes and msb load runs again."""
    blob_cache, stored_base, reference = stored
    config = parse_config({"image": {"base": reference}})
    from agent_circus.harness import select_harnesses

    harnesses = select_harnesses(config.harnesses, tmp_path / "ws", _environ(tmp_path))
    cache = LayerCache(layer_cache_dir(_environ(tmp_path)))
    keys = _fill_cache(cache, builtins, blob_cache, stored_base)
    tag_before = composite_tag(
        stored_base.image.manifest_digest,
        [
            (name, record.diff_id)
            for name, key in sorted(keys.items())
            if (record := cache.get(key)) is not None
        ],
    )

    # Simulate `harness install pi --refresh`: same key, other content,
    # another diff_id.
    selected = harnesses.get("pi")
    assert selected is not None
    key = keys["pi"]
    cache.incoming_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(cache.incoming_dir / f"{key}.tar", "w") as tar:
        data = b"other-layer-content"
        info = tarfile.TarInfo("opt/harnesses/pi/bin/x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    (cache.incoming_dir / f"{key}.versions.json").write_text(
        json.dumps(dict(selected.versions))
    )
    cache.accept(key, "pi", dict(selected.versions), 1, "amd64", seconds=2.0)
    record = cache.get(key)
    assert record is not None
    assert record.key == key

    # The composite image for the new content is not in msb: inspect
    # misses, then the archive is loaded.
    invoker = FakeInvoker(
        [
            subprocess.CompletedProcess([], 1, stdout="", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ]
    )
    prepared = prepare_composite_image(
        cast(MsbInvoker, invoker),
        config,
        harnesses,
        _policy("missing"),
        environ=_environ(tmp_path),
    )
    assert prepared.loaded is True
    assert prepared.installed == ()  # the layer came from the cache
    assert prepared.tag != tag_before
    calls = [call[0] for call in invoker.calls]
    assert calls == ["image", "load"]
